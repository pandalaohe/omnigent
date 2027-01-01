"""Owner-scoped quota snapshots and durable usage readings."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import date
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.codex_rate_limits import fresh_codex_rate_limits
from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.utils import run_write_transaction
from omnigent.entities import Conversation
from omnigent.host.cxrouter_completion_observations import (
    CompletionObservationIndex,
    CompletionObservationRow,
)
from omnigent.host.frames import HARNESS_ADMISSION_MAX_AGE_S, AntigravityUsageBuckets
from omnigent.quota_pace import (
    AgentQuota,
    QuotaTiers,
    WindowPace,
    accept_snapshot,
    agent_quota,
    claude_windows,
    codex_windows,
    quota_line,
    rate_limit_quota,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.host_registry import HostRegistry
from omnigent.server.session_quota_reads import quota_reads
from omnigent.server.usage_evidence import run_usage_cleanup
from omnigent.server.user_preferences_store import (
    CollabSettings,
    SqlAlchemyUserPreferencesStore,
    read_authoritative_collab_policy,
    read_collab_settings,
)
from omnigent.stores.agent_store import AgentStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.usage_evidence_store import UsageEvidenceStore
from omnigent.stores.usage_hours_store import UsageHoursStore
from omnigent.stores.usage_pool_store import (
    UsagePoolConflictError,
    UsagePoolRelationError,
    UsagePoolStore,
)
from omnigent.stores.usage_pricing_store import UsagePricingStore
from omnigent.stores.usage_quota_closings import UsageQuotaClosingStore
from omnigent.stores.usage_requests_store import UsageRequestsStore
from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
from omnigent.usage.account_groups import (
    KIND_MINUTES as _KIND_MINUTES,
)
from omnigent.usage.account_groups import (
    account_group_view,
    build_window_views,
)
from omnigent.usage.account_groups import (
    quota_window_inputs as _quota_window_inputs,
)
from omnigent.usage.activity import (
    MarkSettings,
    ambiguous_native_targets,
    attributed_rows,
    native_activity_targets,
)
from omnigent.usage.analysis import (
    MAX_ANALYSIS_ROWS,
    PoolProjection,
    analysis_totals,
    attribute_rows,
    bounded_span,
    pool_catalog,
)
from omnigent.usage.contract import (
    AccountGroupSection,
    AnalysisAccountTotal,
    AnalysisParentTotal,
    AnalysisSpan,
    AnalysisUnmapped,
    PoolScope,
    PoolTotalView,
    QuotaResolution,
    RouteClaim,
    RouteView,
    UsageAccountView,
    UsageAnalysisView,
    UsageHostView,
    UsageOverview,
    UsagePeriodView,
    UsageReport,
    UsageReportV2,
    UsageWindow,
    UsageWindowView,
    WriteOutcome,
    next_mark,
    parse_usage_report,
    period_of,
    window_start,
)
from omnigent.usage.otlp import UsageDelta
from omnigent.usage.ranges import RangeKey, Span, range_spans
from omnigent.usage.read_cache import UsageReadCache
from omnigent.usage.source_events import report_log_event

_logger = logging.getLogger(__name__)
_DELETE = object()


@dataclass(frozen=True)
class QuotaContext:
    owner_id: str
    host_id: str | None
    agent_id: str | None = None
    model: str | None = None
    product: str | None = None
    pool: str | None = None
    saved_pool: str | None = None
    saved_model: str | None = None
    slot_active: bool = False
    model_override: str | None = None
    reported_model: str | None = None
    harness: str | None = None
    provider_override: str | None = None


_DEFAULT_MAX_ACTIVE_ACCOUNTS = 128
_MIN_MAX_ACTIVE_ACCOUNTS = 32
_MAX_MAX_ACTIVE_ACCOUNTS = 512


def max_active_usage_accounts() -> int:
    """Return the per-owner active usage account limit (default 128, clamped 32..512)."""
    raw = os.environ.get("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS")
    if raw is None or not raw.strip():
        return _DEFAULT_MAX_ACTIVE_ACCOUNTS
    try:
        parsed = int(raw.strip())
    except ValueError:
        _logger.warning(
            "Invalid OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS=%r; falling back to %d",
            raw,
            _DEFAULT_MAX_ACTIVE_ACCOUNTS,
        )
        return _DEFAULT_MAX_ACTIVE_ACCOUNTS
    return max(_MIN_MAX_ACTIVE_ACCOUNTS, min(_MAX_MAX_ACTIVE_ACCOUNTS, parsed))


class UsageAccountLimitError(ValueError):
    """The owner already reached the configured active reported accounts limit."""


class UsageWriterConflictError(ValueError):
    """Replacement and additive activity cannot share an account."""


class UsageStorageUnavailableError(RuntimeError):
    """Writer admission requires a complete reading of durable account authority."""


class UsageAccountGroupError(ValueError):
    """An account group or route claim violates structural or uniqueness rules."""


_ENDPOINT_ID_RE = re.compile(r"^ep-[0-9a-f]{12}$")


@dataclass(frozen=True)
class _RouteTarget:
    host_id: str | None = None
    product: str | None = None
    model: str | None = None
    full_model: str | None = None
    route_prefix: str | None = None
    endpoint: str | None = None
    is_launcher: bool | None = None
    from_array: bool = False


@dataclass(frozen=True)
class _QuotaResolutionSnapshot:
    owner: str
    now: float
    sampled_at: float
    settings: Any
    model_groups: Any
    tiers: QuotaTiers
    raw_accounts: dict[str, dict[str, Any]]
    raw_account_items: list[tuple[str, dict[str, Any]]]
    archived_ids: frozenset[str]
    group_decls: dict[str, AccountGroupSection]
    codex_native_pool: str
    display_records: list[tuple[str | None, str, dict[str, Any]]]
    host_id: str | None
    account_scopes: dict[str, PoolScope | None]
    visible_account_ids: set[str] | None
    preferences_unreadable: bool = False


def _account_sort_ts(record: dict[str, Any]) -> float:
    group_obs = ((record.get("sections") or {}).get("account_group") or {}).get("observed_at")
    return float(record.get("read_at") or record.get("last_attempt_at") or group_obs or 0)


def _has_active_account_group(record: dict[str, Any]) -> AccountGroupSection | None:
    raw = (record.get("report") or {}).get("account_group")
    section = (record.get("sections") or {}).get("account_group") or {}
    if not isinstance(raw, dict) or section.get("cleared"):
        return None
    try:
        return AccountGroupSection.model_validate(raw)
    except ValidationError:
        return None


def _record_parent_account_id(record: Mapping[str, Any]) -> str | None:
    report = record.get("report")
    if not isinstance(report, Mapping):
        return None
    parent = report.get("parent_account_id")
    if isinstance(parent, str) and parent:
        return parent
    relation = report.get("pool_relation")
    if isinstance(relation, Mapping):
        rel_parent = relation.get("parent_account_id") or relation.get("target_account")
        if isinstance(rel_parent, str) and rel_parent:
            return rel_parent
    return None


def _record_is_archived(record: Mapping[str, Any]) -> bool:
    return bool(
        record.get("archived_at") is not None
        or (record.get("report") or {}).get("status") == "archived"
    )


def _record_is_windowless_attachment(record: Mapping[str, Any]) -> bool:
    report = record.get("report")
    if not isinstance(report, Mapping):
        return False
    if report.get("windows") or report.get("balances"):
        return False
    if _has_active_account_group(dict(record)) is not None:
        return False
    route_raw = report.get("route")
    route_sec = (record.get("sections") or {}).get("route") or {}
    if isinstance(route_raw, Mapping) and not route_sec.get("cleared"):
        return False
    return _record_parent_account_id(record) is not None


def _report_is_windowless_attachment(report: UsageReportV2) -> bool:
    return (
        (report.parent_account_id is not None or report.pool_relation is not None)
        and not report.windows
        and not report.balances
        and report.account_group is None
        and report.route is None
    )


def _attachment_activity_target(
    account_id: str,
    records: Mapping[str, Mapping[str, Any]],
    targets: Mapping[str, Any],
) -> str | None:
    rec = records.get(account_id)
    if rec is None or not _record_is_windowless_attachment(rec):
        return None
    rel = (rec.get("report") or {}).get("pool_relation")
    if isinstance(rel, Mapping) and rel.get("channel") == "quota":
        return None
    seen: set[str] = {account_id}
    current: str | None = _record_parent_account_id(rec)
    while current is not None and current not in seen:
        if current in targets:
            return current
        parent_rec = records.get(current)
        if parent_rec is None or not _record_is_windowless_attachment(parent_rec):
            return current if current in targets else None
        seen.add(current)
        current = _record_parent_account_id(parent_rec)
    return None


def resolve_pool_scope(
    pool: str,
    settings: Any = None,
    group_decl: AccountGroupSection | None = None,
    record: Mapping[str, Any] | None = None,
    *,
    model_groups: Any = None,
) -> PoolScope | None:
    """Resolve effective PoolScope (TileLimits > AccountGroupSection > record.host_id)."""
    choice = getattr(settings, "session_choice", settings) if settings is not None else None
    limits = getattr(choice, "limits", None)
    if isinstance(limits, Mapping):
        direct = limits.get(pool)
        if getattr(direct, "scope", None) is not None:
            return direct.scope
        if model_groups is not None:
            from omnigent.models.model_reference import canonical_pool, canonical_pool_values

            canon = canonical_pool(pool, model_groups)
            canon_limits = canonical_pool_values(dict(limits), model_groups)
            matched = canon_limits.get(canon)
            if getattr(matched, "scope", None) is not None:
                return matched.scope
    if group_decl is not None:
        if group_decl.scope is not None:
            return group_decl.scope
        if len(group_decl.hosts) > 1:
            return PoolScope(mode="shared")
        if len(group_decl.hosts) == 1:
            return PoolScope(mode="exclusive", host_id=group_decl.hosts[0])
    if record is not None:
        group_from_record = _has_active_account_group(dict(record))
        if group_from_record is not None:
            if group_from_record.scope is not None:
                return group_from_record.scope
            if len(group_from_record.hosts) > 1:
                return PoolScope(mode="shared")
            if len(group_from_record.hosts) == 1:
                return PoolScope(mode="exclusive", host_id=group_from_record.hosts[0])
        rec_windows_host = ((record.get("sections") or {}).get("windows") or {}).get("host_id")
        rec_host = (
            rec_windows_host
            if isinstance(rec_windows_host, str) and rec_windows_host
            else record.get("host_id")
        )
        if isinstance(rec_host, str) and rec_host:
            return PoolScope(mode="exclusive", host_id=rec_host)
    return None


def _select_scope_display_records(
    records: list[tuple[str | None, str, dict[str, Any]]],
    *,
    host_id: str | None,
    scope: PoolScope | None,
) -> tuple[list[tuple[str | None, str, dict[str, Any]]], str | None]:
    """Filter native display records by target host and explicit PoolScope."""
    if host_id is None:
        return records, None
    if scope is not None and scope.mode == "exclusive":
        if host_id != scope.host_id:
            return [], None
        return [item for item in records if item[0] == scope.host_id], None
    if scope is not None and scope.mode == "shared":
        exact = [item for item in records if item[0] == host_id]
        if exact:
            return exact, None
        newest = max(
            records,
            key=lambda item: float(item[2].get("read_at") or item[2].get("last_attempt_at") or 0),
            default=None,
        )
        if newest is None:
            return [], None
        return [newest], newest[0]
    exact = [item for item in records if item[0] == host_id]
    if exact:
        return exact, None
    if any(item[0] is not None for item in records):
        return [], None
    return [item for item in records if item[0] is None], None


def _declared_record_hosts(record: Mapping[str, Any]) -> tuple[str, ...] | None:
    group_decl = _has_active_account_group(dict(record))
    if group_decl is not None and group_decl.hosts:
        return tuple(group_decl.hosts)
    raw_route = (record.get("report") or {}).get("route")
    route_sec = (record.get("sections") or {}).get("route") or {}
    if isinstance(raw_route, Mapping) and not route_sec.get("cleared"):
        hosts: list[str] = []
        single = raw_route.get("host_id")
        if isinstance(single, str) and single:
            hosts.append(single)
        many = raw_route.get("host_ids")
        if isinstance(many, list):
            for item in many:
                if isinstance(item, str) and item and item not in hosts:
                    hosts.append(item)
        if hosts:
            return tuple(hosts)
    return None


def _account_visible_for_host(
    record: Mapping[str, Any],
    host_id: str | None,
    scope: PoolScope | None,
) -> tuple[bool, str | None]:
    """Return (visible, borrowed_source_host) for a reported account record."""
    if host_id is None:
        return True, None
    rec_host = record.get("host_id") if isinstance(record.get("host_id"), str) else None
    declared_hosts = _declared_record_hosts(record)
    windows_host = ((record.get("sections") or {}).get("windows") or {}).get("host_id")
    effective_rec_host = (
        windows_host if isinstance(windows_host, str) and windows_host else rec_host
    )
    if scope is not None and scope.mode == "exclusive":
        if host_id != scope.host_id:
            return False, None
        if declared_hosts is not None:
            return (host_id in declared_hosts), None
        if effective_rec_host is not None and effective_rec_host != scope.host_id:
            return False, None
        return True, None
    if declared_hosts is not None:
        if host_id not in declared_hosts:
            return False, None
        return True, None
    if scope is not None and scope.mode == "shared":
        if effective_rec_host is not None and effective_rec_host != host_id:
            return True, effective_rec_host
        return True, None
    if effective_rec_host is not None and effective_rec_host != host_id:
        return False, None
    return True, None


def _route_allows_native(
    target: _RouteTarget | None,
    is_official: bool | None = None,
) -> bool:
    if is_official is False:
        return False
    if target is None:
        return True
    if target.endpoint is not None:
        return False
    if target.route_prefix is not None and target.route_prefix != target.product:
        return False
    return True


def _finite_number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number):
            return number
    return None


def _section_evidence_at(section: Mapping[str, Any] | None, fallback_obs: float) -> float | None:
    received = _finite_number((section or {}).get("first_received_at"))
    if received is None:
        return None
    obs = _finite_number((section or {}).get("observed_at"))
    if obs is None:
        obs = fallback_obs
    return min(obs, received)


def _implicit_windows_section(record: Mapping[str, Any]) -> dict[str, Any] | None:
    sections = record.get("sections")
    if isinstance(sections, dict) and isinstance(sections.get("windows"), dict):
        return sections["windows"]
    if any(record.get(k) is not None for k in ("read_at", "last_attempt_at")):
        sec: dict[str, Any] = {
            k: record.get(k)
            for k in (
                "read_at",
                "fresh_until",
                "last_attempt_at",
                "last_attempt_status",
                "reserve_read_at",
            )
            if k in record
        }
        if "first_received_at" in record:
            sec["first_received_at"] = record["first_received_at"]
        return sec
    return None


def _merge_account_records(
    in_mem: dict[str, Any] | None,
    db_row: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Merge cached and durable usage.account records without promoting replay timestamps."""
    if in_mem is None:
        return deepcopy(db_row) if db_row is not None else None
    if db_row is None:
        return deepcopy(in_mem)
    db_last = float(db_row.get("last_report_at") or db_row.get("last_attempt_at") or 0.0)
    in_last = float(in_mem.get("last_report_at") or in_mem.get("last_attempt_at") or 0.0)
    merged = deepcopy(in_mem if in_last >= db_last else db_row)
    other = db_row if in_last >= db_last else in_mem
    for field in (
        "last_report_at",
        "last_attempt_at",
        "last_unavailable_at",
        "last_activity_read_at",
    ):
        m_val = _finite_number(merged.get(field))
        o_val = _finite_number(other.get(field))
        if m_val is not None or o_val is not None:
            merged[field] = max(v for v in (m_val, o_val) if v is not None)
    m_arch = _finite_number(merged.get("archived_at"))
    o_arch = _finite_number(other.get("archived_at"))
    if o_arch is not None and (m_arch is None or o_arch > m_arch):
        merged_last = _finite_number(merged.get("last_report_at")) or 0.0
        if o_arch >= merged_last:
            merged["archived_at"] = o_arch
            if other.get("archived_reason") is not None:
                merged["archived_reason"] = deepcopy(other["archived_reason"])
            merged.setdefault("report", {})["status"] = "archived"
    merged_sections = dict(merged.get("sections") or {})
    other_sections = other.get("sections") or {}
    merged_report = dict(merged.get("report") or {})
    other_report = other.get("report") or {}
    for sec_name in ("windows", "balances", "account_group", "route"):
        m_sec = (
            _implicit_windows_section(merged)
            if sec_name == "windows"
            else merged_sections.get(sec_name)
        )
        o_sec = (
            _implicit_windows_section(other)
            if sec_name == "windows"
            else other_sections.get(sec_name)
        )
        if not isinstance(m_sec, dict) and not isinstance(o_sec, dict):
            continue
        if isinstance(o_sec, dict) and not isinstance(m_sec, dict):
            merged_sections[sec_name] = deepcopy(o_sec)
            if o_sec.get("cleared"):
                merged_report.pop(sec_name, None)
            elif sec_name in other_report:
                merged_report[sec_name] = deepcopy(other_report[sec_name])
            if sec_name == "windows":
                for field in (
                    "read_at",
                    "fresh_until",
                    "last_attempt_at",
                    "last_attempt_status",
                    "reserve_read_at",
                    "first_received_at",
                ):
                    if field in o_sec:
                        merged[field] = deepcopy(o_sec[field])
                    elif field == "first_received_at":
                        merged.pop("first_received_at", None)
            continue
        if not isinstance(m_sec, dict) or not isinstance(o_sec, dict):
            continue
        if sec_name in ("account_group", "route"):
            m_ts = float(m_sec.get("last_attempt_at") or m_sec.get("observed_at") or 0.0)
            o_ts = float(o_sec.get("last_attempt_at") or o_sec.get("observed_at") or 0.0)
        else:
            m_ts = float(m_sec.get("last_attempt_at") or m_sec.get("read_at") or 0.0)
            o_ts = float(o_sec.get("last_attempt_at") or o_sec.get("read_at") or 0.0)
        if o_ts > m_ts:
            merged_sections[sec_name] = deepcopy(o_sec)
            if o_sec.get("cleared"):
                merged_report.pop(sec_name, None)
            elif sec_name in other_report:
                merged_report[sec_name] = deepcopy(other_report[sec_name])
            if sec_name == "windows":
                for field in (
                    "read_at",
                    "fresh_until",
                    "last_attempt_at",
                    "last_attempt_status",
                    "reserve_read_at",
                    "first_received_at",
                ):
                    if field in o_sec:
                        merged[field] = deepcopy(o_sec[field])
                    elif field == "first_received_at":
                        merged.pop("first_received_at", None)
        elif o_ts == m_ts:
            if o_sec.get("cleared") and not m_sec.get("cleared"):
                merged_sections[sec_name] = deepcopy(o_sec)
                merged_report.pop(sec_name, None)
            elif bool(m_sec.get("cleared")) == bool(o_sec.get("cleared")):
                tie_sec = dict(m_sec)
                if sec_name in ("windows", "account_group"):
                    evidence_keys = (
                        "source",
                        "explicit_source",
                        "with_group_at",
                        "with_windows_at",
                    )
                    if any(m_sec.get(key) != o_sec.get(key) for key in evidence_keys):
                        for key in evidence_keys:
                            tie_sec.pop(key, None)
                m_recv = _finite_number(m_sec.get("first_received_at"))
                o_recv = _finite_number(o_sec.get("first_received_at"))
                if m_recv is not None and o_recv is not None:
                    tie_sec["first_received_at"] = min(m_recv, o_recv)
                else:
                    tie_sec.pop("first_received_at", None)
                m_fu = _finite_number(m_sec.get("fresh_until"))
                o_fu = _finite_number(o_sec.get("fresh_until"))
                if m_fu is not None and o_fu is not None:
                    tie_sec["fresh_until"] = min(m_fu, o_fu)
                merged_sections[sec_name] = tie_sec
                if sec_name == "windows":
                    if "first_received_at" in tie_sec:
                        merged["first_received_at"] = tie_sec["first_received_at"]
                    else:
                        merged.pop("first_received_at", None)
                    if "fresh_until" in tie_sec:
                        merged["fresh_until"] = tie_sec["fresh_until"]
    merged["sections"] = merged_sections
    merged["report"] = merged_report
    return merged


def _record_is_active(
    records_by_id: dict[str, dict[str, Any]],
    account_id: str,
    now: float,
    visiting: set[str] | None = None,
) -> bool:
    record = records_by_id.get(account_id)
    if record is None or _record_is_archived(record) or _record_is_windowless_attachment(record):
        return False
    decl = _has_active_account_group(record)
    if decl is None:
        return not _silent_account(record, now)
    seen = visiting or set()
    if account_id in seen:
        return not _silent_account(record, now)
    next_seen = seen | {account_id}
    if any(
        m.account_id is not None and _record_is_active(records_by_id, m.account_id, now, next_seen)
        for m in decl.members
    ):
        return True
    return not _silent_account(record, now)


def _parse_route_target(route: str) -> _RouteTarget:
    raw = route.strip()
    if not raw:
        return _RouteTarget()
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            model = data.get("model") if isinstance(data.get("model"), str) else None
            prefix, sep, mod_name = (model or "").partition("/")
            return _RouteTarget(
                host_id=data.get("host_id") if isinstance(data.get("host_id"), str) else None,
                product=data.get("product") if isinstance(data.get("product"), str) else None,
                model=mod_name if sep and mod_name else model,
                full_model=model,
                route_prefix=(
                    data.get("route_prefix")
                    if isinstance(data.get("route_prefix"), str)
                    else (prefix if sep else None)
                ),
                endpoint=data.get("endpoint") if isinstance(data.get("endpoint"), str) else None,
                is_launcher=(
                    data.get("launcher") if isinstance(data.get("launcher"), bool) else None
                ),
            )
    if raw.startswith("["):
        try:
            binding = json.loads(raw)
        except ValueError:
            binding = None
        if isinstance(binding, list) and len(binding) >= 3:
            host_id = binding[0] if isinstance(binding[0], str) else None
            product = binding[1] if isinstance(binding[1], str) else None
            provider_val = binding[2] if isinstance(binding[2], str) else None
            if provider_val and "/" in provider_val:
                prefix, _, mod_name = provider_val.partition("/")
                return _RouteTarget(
                    host_id=host_id,
                    product=product,
                    model=mod_name or None,
                    full_model=provider_val,
                    route_prefix=prefix or None,
                    endpoint=prefix if _ENDPOINT_ID_RE.fullmatch(prefix) else None,
                    from_array=True,
                )
            if provider_val and _ENDPOINT_ID_RE.fullmatch(provider_val):
                return _RouteTarget(
                    host_id=host_id, product=product, endpoint=provider_val, from_array=True
                )
            route_val = provider_val if provider_val and provider_val != "default" else None
            return _RouteTarget(
                host_id=host_id,
                product=product,
                model=None,
                full_model=route_val,
                route_prefix=route_val,
                from_array=True,
            )
    if ":" in raw:
        prod, _, mod = raw.partition(":")
        prefix, sep, mod_name = mod.partition("/")
        return _RouteTarget(
            product=prod or None,
            model=mod_name if sep and mod_name else (mod or None),
            full_model=mod or None,
            route_prefix=prefix if sep else (mod or None),
        )
    if "/" in raw:
        prefix, _, mod = raw.partition("/")
        return _RouteTarget(
            model=mod or raw,
            full_model=raw,
            route_prefix=prefix or None,
        )
    if raw in {"claude", "codex", "antigravity", "pi"}:
        return _RouteTarget(product=raw)
    return _RouteTarget(model=raw, full_model=raw, route_prefix=raw)


def _route_state_for_view(
    view: UsageAccountView,
) -> Literal["usable", "limited", "stopped", "unknown"]:
    if view.state in {"unknown", "disabled"}:
        return "unknown"
    if view.state == "exhausted":
        return "limited"
    if view.state == "stopped":
        return "stopped"
    return "usable"


def _agent_quota_from_view(view: UsageAccountView) -> AgentQuota:
    if view.state == "unknown":
        return AgentQuota("unknown", None, None, (), reason=view.reason)
    if view.state == "disabled":
        return AgentQuota("unknown", None, None, (), reason="no_report")
    paces = tuple(
        WindowPace(
            label=w.id,
            remaining_pct=float(w.remaining_pct),
            time_left_s=float(w.time_left_s),
            pace_pct=float(w.pace_pct),
            state=w.state,
        )
        for w in view.windows
        if w.remaining_pct is not None and w.time_left_s is not None and w.pace_pct is not None
    )
    return AgentQuota(view.state, view.pace_pct, view.deciding_window, paces, reason=view.reason)


def _fresh(snapshot: dict[str, Any], now: float) -> bool:
    if not accept_snapshot(snapshot.get("captured_at"), now=now):
        return False
    fresh_until = snapshot.get("fresh_until")
    return fresh_until is None or (
        isinstance(fresh_until, (int, float))
        and not isinstance(fresh_until, bool)
        and now <= fresh_until
    )


_MAX_RETAINED_WINDOWS = 16
_MAX_PROJECTED_WINDOWS = 32
_ACCOUNT_SILENCE_SECONDS = 7 * 86400
_GATEWAY_CARD_ID = re.compile(r"gw-[0-9a-f]{28}")


def _first_account_observation(record: dict[str, Any], default: float) -> float:
    if record.get("first_seen_at") is not None:
        return record["first_seen_at"]
    return min(
        (
            float(at)
            for at in (
                (record.get("report_log") or [{}])[0].get("at"),
                record.get("read_at"),
                record.get("last_attempt_at"),
                record.get("last_report_at"),
            )
            if at is not None
        ),
        default=default,
    )


def _silent_account(record: dict[str, Any], now: float) -> bool:
    sections = record.get("sections") or {}
    balances = sections.get("balances") or {}
    report = record.get("report")
    group_section = sections.get("account_group") or {}
    route_section = sections.get("route") or {}
    has_quota_reading = (
        report is None or report.get("windows") or record.get("activity_writer") == "otlp"
    )
    has_group = isinstance(report, dict) and report.get("account_group") is not None
    has_route = isinstance(report, dict) and report.get("route") is not None
    latest = max(
        float(record.get("read_at") or 0) if has_quota_reading else 0,
        float(balances.get("read_at") or 0),
        float(record.get("last_activity_read_at") or 0),
        float(group_section.get("observed_at") or 0) if has_group else 0,
        float(route_section.get("observed_at") or 0) if has_route else 0,
    )
    return (latest or _first_account_observation(record, now)) < now - _ACCOUNT_SILENCE_SECONDS


def _reserve_read_at(previous: dict[str, Any], observed: float, now: float) -> float:
    # Replaying a capture must not move its original receipt time forward.
    if previous.get("read_at") == observed:
        now = min(now, previous.get("reserve_read_at") or observed)
    return min(observed, now)


def _bound_last_windows(retained: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Keep durable retained reserve history bounded well below the snapshot decode limit."""
    if len(retained) <= _MAX_RETAINED_WINDOWS:
        return retained
    newest = sorted(
        retained.items(),
        key=lambda item: float(item[1].get("read_at") or 0),
        reverse=True,
    )
    return dict(newest[:_MAX_RETAINED_WINDOWS])


def _record_last_windows(
    record: dict[str, Any],
    windows: list[UsageWindow],
    observed: float,
    now: float,
    *,
    lockout_publication: bool = False,
) -> None:
    """Retain the newest unexpired reading per window id for reserve continuity."""
    retained: dict[str, dict[str, Any]] = {}
    for wid, entry in (record.get("last_windows") or {}).items():
        if not isinstance(entry, dict) or not isinstance(entry.get("window"), dict):
            continue
        reset = entry["window"].get("resets_at")
        if reset is not None and float(reset) <= now:
            continue
        retained[wid] = deepcopy(entry)
    for window in windows:
        if window.percent_used is None and (
            window.used_value is None or window.limit_value is None or window.limit_value <= 0
        ):
            continue
        if window.resets_at is not None and float(window.resets_at) <= now:
            continue
        previous = retained.get(window.id)
        if previous is None or observed >= float(previous.get("read_at") or 0):
            retained[window.id] = {
                "window": window.model_dump(mode="json", exclude_none=True),
                "read_at": observed,
            }
            if lockout_publication and window.percent_used == 100:
                retained[window.id]["lockout_published_at"] = observed
    if retained:
        record["last_windows"] = _bound_last_windows(retained)
    else:
        record.pop("last_windows", None)


def _seed_last_windows_from_stored(
    record: dict[str, Any],
    raw_report: dict[str, Any] | None,
    read_at: object,
    now: float,
) -> None:
    """Seed retained windows from a pre-upgrade stored report before overwriting it."""
    if record.get("last_windows") or not isinstance(raw_report, dict):
        return
    if not isinstance(read_at, (int, float)) or isinstance(read_at, bool):
        return
    try:
        previous = parse_usage_report(raw_report)
    except ValidationError:
        return
    if previous.windows:
        _record_last_windows(record, previous.windows, float(read_at), now)


def _lockout_publication(record: dict[str, Any], window_id: str, last_attempt: float) -> float:
    active = (record.get("window_readings") or {}).get(window_id) or {}
    if (active.get("window") or {}).get("percent_used") == 100:
        return float(active.get("captured_at") or last_attempt)
    entry = (record.get("last_windows") or {}).get(window_id) or {}
    if (entry.get("window") or {}).get("percent_used") == 100:
        return float(entry.get("lockout_published_at") or last_attempt)
    windows = (record.get("report") or {}).get("windows") or []
    if any(window["id"] == window_id and window.get("percent_used") == 100 for window in windows):
        return last_attempt
    return 0


def _replays_retired_lockout(
    window: UsageWindow, observed: float, retirements: dict[str, Any]
) -> bool:
    published, _ = _retirement_order(retirements.get(window.id))
    return window.percent_used == 100 and observed <= published


def _retirement_order(entry: Any) -> tuple[float, float]:
    if isinstance(entry, dict):
        return float(entry["published_at"]), float(entry["read_at"])
    # Early fences stored just the publication timestamp.
    return float(entry or 0), 0


def _record_fenced_observations(
    record: dict[str, Any], windows: list[UsageWindow], observed: float
) -> None:
    retirements = record.get("quota_lockout_retirements") or {}
    for window in windows:
        if window.id in retirements:
            published, _ = _retirement_order(retirements[window.id])
            retirements[window.id] = {"published_at": published, "read_at": observed}


def _active_window_readings(record: dict[str, Any]) -> dict[str, dict[str, Any]]:
    readings = record.get("window_readings")
    if readings is None:
        readings = {
            window["id"]: {
                "window": window,
                "captured_at": record.get("read_at"),
                "fresh_until": record.get("fresh_until"),
            }
            for window in (record.get("report") or {}).get("windows", [])
        }
    if record.get("last_attempt_status") == "unavailable":
        return {window_id: entry | {"withdrawn": True} for window_id, entry in readings.items()}
    return readings


def _post_fence_lockouts(
    record: dict[str, Any], windows: list[UsageWindow], observed: float
) -> set[str]:
    retirements = record.get("quota_lockout_retirements")
    if not retirements:
        return set()
    active = _active_window_readings(record)
    retained = record.get("last_windows") or {}
    result: set[str] = set()
    for window in windows:
        if window.percent_used != 100 or window.id not in retirements:
            continue
        fence, measured = _retirement_order(retirements[window.id])
        last_read = max(
            measured,
            (active.get(window.id) or {}).get("captured_at") or 0,
            (retained.get(window.id) or {}).get("read_at") or 0,
        )
        if observed > fence and observed >= last_read:
            result.add(window.id)
    return result


def _merge_window_readings(
    record: dict[str, Any],
    windows: list[UsageWindow],
    written: list[UsageWindow],
    observed: float,
    fresh_until: float | None,
    *,
    preserve_previous: bool,
) -> list[dict[str, Any]]:
    """Retain independent timestamps only when readings from different reports are combined."""
    previous = _active_window_readings(record)
    incoming: dict[str, dict[str, Any]] = {
        window.id: {
            "window": window.model_dump(mode="json", exclude_none=True),
            "captured_at": observed,
            "fresh_until": fresh_until,
        }
        for window in written
    }
    if preserve_previous:
        merged = previous | incoming
        if len(merged) > _MAX_PROJECTED_WINDOWS:
            # Admit the written windows even when the account already holds a full projection.
            carried = sorted(
                (window_id for window_id in previous if window_id not in incoming),
                key=lambda window_id: previous[window_id]["captured_at"] or 0,
                reverse=True,
            )
            keep = set(carried[: _MAX_PROJECTED_WINDOWS - len(incoming)]) | incoming.keys()
            merged = {
                window_id: reading for window_id, reading in merged.items() if window_id in keep
            }
    else:
        merged = {}
        for window in windows:
            reading = incoming.get(window.id) or previous.get(window.id)
            if reading is not None:
                merged[window.id] = reading
    if merged.keys() == incoming.keys():
        record.pop("window_readings", None)
    else:
        record["window_readings"] = merged
    return [entry["window"] for entry in merged.values()]


def _account_windows(
    record: dict[str, Any], report: UsageReport | UsageReportV2 | None
) -> list[UsageWindow]:
    if "window_readings" in record:
        return [
            UsageWindow.model_validate(reading["window"])
            for reading in record["window_readings"].values()
        ]
    return report.windows if report is not None else []


def _window_reading_fresh(reading: dict[str, Any], now: float) -> bool:
    return not reading.get("withdrawn") and _fresh(reading, now)


# Re-exported helper from omnigent.usage.account_groups keeps local signature stable.


def _fresh_routing_snapshot(snapshot: dict[str, Any], now: float) -> dict[str, Any] | None:
    if not snapshot.get("per_window_timing"):
        return snapshot if _fresh(snapshot, now) else None
    windows = [window for window in snapshot["windows"] if _window_reading_fresh(window, now)]
    if not windows:
        return None
    return snapshot | {
        "captured_at": max(window["captured_at"] for window in windows),
        "windows": windows,
    }


def _account_routing_snapshot(
    record: dict[str, Any],
    provider: str,
    observed: float,
    fresh_until: float | None,
    windows: list[UsageWindow],
) -> dict[str, Any]:
    timings = record.get("window_readings")
    return {
        "provider": provider,
        "captured_at": max(
            (timings[window.id]["captured_at"] or 0 for window in windows),
            default=observed,
        )
        if timings
        else observed,
        "fresh_until": fresh_until,
        "pinned_period": record.get("pinned_window"),
        **({"per_window_timing": True} if timings and windows else {}),
        "windows": [
            {
                "id": window.id,
                "kind": window.kind,
                "label": window.id,
                "aria_label": window.label or window.id,
                "used_percent": window.percent_used,
                "duration_mins": window.window_minutes,
                "resets_at": window.resets_at,
                "used_value": window.used_value,
                "limit_value": window.limit_value,
                "unit": window.unit,
                **(
                    {
                        "captured_at": timings[window.id]["captured_at"],
                        "fresh_until": timings[window.id]["fresh_until"],
                        "withdrawn": bool(timings[window.id].get("withdrawn")),
                    }
                    if timings
                    else {}
                ),
            }
            for window in windows
        ],
    }


def _windows_host_id(record: dict[str, Any]) -> str | None:
    windows_section = (record.get("sections") or {}).get("windows")
    if isinstance(windows_section, dict) and windows_section.get("host_id") is not None:
        return windows_section.get("host_id")
    return record.get("host_id")


def _is_weekly_window(window: UsageWindow) -> bool:
    if window.kind == "weekly_model":
        return False
    return window.kind == "weekly" or window.window_minutes == 10080 or window.label == "7d"


def _board_weekly_id(report: UsageReport | UsageReportV2 | None) -> str:
    if report is not None:
        if any(window.id == "7d" for window in report.windows):
            return "7d"
        for window in report.windows:
            if _is_weekly_window(window):
                return window.id
    return "7d"


def _map_native_weekly_window(
    windows: list[UsageWindow],
    product: str,
    target_id: str = "7d",
) -> list[UsageWindow]:
    """Map a native probe's primary weekly window to the board account's reserve window id."""
    if any(window.id == target_id for window in windows):
        return windows
    weekly = [index for index, window in enumerate(windows) if _is_weekly_window(window)]
    if not weekly:
        return windows
    prefix = f"{product}-"
    product_weekly = [
        index
        for index in weekly
        if windows[index].id == "7d" or windows[index].id.startswith(prefix)
    ]
    candidates = product_weekly or (weekly if len(weekly) == 1 else [])
    if not candidates:
        return windows
    chosen = next(
        (index for index in candidates if windows[index].kind == "weekly"),
        candidates[0],
    )
    mapped = list(windows)
    mapped[chosen] = mapped[chosen].model_copy(update={"id": target_id, "kind": "weekly"})
    return mapped


def _translated_native_last_windows(
    native_record: dict[str, Any],
    product: str,
    target_id: str,
) -> dict[str, dict[str, Any]]:
    """Project a native record's retained (or pre-upgrade snapshot) windows into board IDs."""
    source_map = native_record.get("last_windows")
    entries: list[tuple[UsageWindow, float]] = []
    if isinstance(source_map, dict) and source_map:
        for entry in source_map.values():
            if not isinstance(entry, dict):
                continue
            raw_window = entry.get("window")
            entry_read_at = entry.get("read_at")
            if not isinstance(raw_window, dict) or not isinstance(entry_read_at, (int, float)):
                continue
            try:
                parsed = UsageWindow.model_validate(raw_window)
            except ValidationError:
                continue
            entries.append((parsed, float(entry_read_at)))
    else:
        read_at = native_record.get("read_at")
        snapshot = native_record.get("snapshot")
        if (
            isinstance(snapshot, dict)
            and isinstance(read_at, (int, float))
            and not isinstance(read_at, bool)
        ):
            entries = [(window, float(read_at)) for window in _native_windows(snapshot, product)]
    if not entries:
        return {}
    mapped_windows = _map_native_weekly_window([w for w, _ in entries], product, target_id)
    translated: dict[str, dict[str, Any]] = {}
    for mapped, (_, entry_read_at) in zip(mapped_windows, entries, strict=True):
        prev = translated.get(mapped.id)
        if prev is None or entry_read_at >= float(prev.get("read_at") or 0):
            translated[mapped.id] = {
                "window": mapped.model_dump(mode="json", exclude_none=True),
                "read_at": entry_read_at,
            }
    return translated


def _safe_id(value: object, fallback: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_-]", "-", str(value or fallback)).strip("-")
    return (text or fallback)[:32]


def _minutes(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return int(value)


def _codex_limit_models(limit_id: str) -> list[str] | None:
    low = limit_id.strip().lower()
    if low in {"", "codex", "default"}:
        return None
    return list(dict.fromkeys([low.replace("_", "-"), low]))


def _claude_weekly_models(window_id: str, label: str, kind: str) -> list[str] | None:
    if kind != "weekly_model":
        return None
    text = f"{window_id} {label}".lower()
    for family in ("sonnet", "opus", "haiku"):
        if family in text:
            return [f"claude-{family}"]
    return None


def _native_windows(snapshot: dict[str, Any], product: str) -> list[UsageWindow]:
    result: list[UsageWindow] = []
    if product == "codex" and isinstance(snapshot.get("limits"), list):
        for bucket in snapshot["limits"]:
            if not isinstance(bucket, dict):
                continue
            limit_id = str(bucket.get("limit_id") or "codex")
            bucket_models = _codex_limit_models(limit_id)
            for index, raw in enumerate(bucket.get("windows") or []):
                if not isinstance(raw, dict):
                    continue
                minutes = _minutes(raw.get("window_duration_mins"))
                if minutes is None:
                    continue
                kind = raw.get("kind")
                result.append(
                    UsageWindow(
                        id=_safe_id(f"{limit_id}-{kind or index}", f"window-{index}"),
                        kind=(
                            "session"
                            if kind == "primary"
                            else "weekly"
                            if kind == "secondary"
                            else "other"
                        ),
                        label=f"{minutes / 60:g}h" if minutes % 1440 else f"{minutes / 1440:g}d",
                        percent_used=raw.get("used_percent"),
                        window_minutes=int(minutes),
                        resets_at=raw.get("resets_at"),
                        models=list(bucket_models) if bucket_models is not None else None,
                    )
                )
        return result
    for index, raw in enumerate(snapshot.get("windows") or []):
        if not isinstance(raw, dict):
            continue
        label = raw.get("label")
        minutes = _minutes(raw.get("duration_mins"))
        if not isinstance(label, str):
            continue
        if minutes is None and all(
            raw.get(field) is None for field in ("used_value", "used_percent")
        ):
            continue
        window_id = _safe_id(raw.get("id") or label, f"window-{index}")
        resolved_kind = (
            raw.get("kind")
            if raw.get("kind") in {"session", "weekly", "weekly_model", "monthly"}
            else "weekly"
            if label == "w"
            else "session"
            if label == "5h"
            else "other"
        )
        raw_models = raw.get("models") if isinstance(raw.get("models"), list) else None
        inferred_models = (
            _claude_weekly_models(window_id, label, str(resolved_kind))
            if product == "claude" and raw_models is None
            else raw_models
        )
        result.append(
            UsageWindow(
                id=window_id,
                kind=resolved_kind,
                label=raw.get("aria_label") or label,
                percent_used=raw.get("used_percent"),
                window_minutes=minutes,
                resets_at=raw.get("resets_at"),
                used_value=raw.get("used_value"),
                limit_value=raw.get("limit_value"),
                unit=raw.get("unit"),
                models=inferred_models,
            )
        )
    return result


class AgentQuotaService:
    """One server's advisory cache, isolated by workspace and owner."""

    def __init__(
        self,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None,
        preferences_store: SqlAlchemyUserPreferencesStore | None,
        host_registry: HostRegistry | None,
        host_store: HostStore | None,
        snapshot_store: UsageSnapshotStore | None = None,
        *,
        usage_enabled: bool = True,
        hours_store: UsageHoursStore | None = None,
        requests_store: UsageRequestsStore | None = None,
        mark_settings: MarkSettings | None = None,
        agent_store: AgentStore | None = None,
        agent_cache: AgentCache | None = None,
        pool_store: UsagePoolStore | None = None,
        pricing_store: UsagePricingStore | None = None,
        quota_closing_store: UsageQuotaClosingStore | None = None,
        event_store: UsageEvidenceStore | None = None,
    ) -> None:
        self.conversations = conversation_store
        self.permissions = permission_store
        self.preferences = preferences_store
        self.host_registry = host_registry
        self.host_store = host_store
        self.snapshot_store = snapshot_store
        self.usage_enabled = usage_enabled
        self.hours_store = hours_store
        self.requests_store = requests_store
        self.pool_store = pool_store
        self.pricing_store = pricing_store
        self.quota_closing_store = quota_closing_store
        self.event_store = event_store
        self.mark_settings = mark_settings or MarkSettings()
        self.agent_store = agent_store
        self.agent_cache = agent_cache
        self._snapshots: dict[tuple[int, str, str | None, str], dict[str, Any]] = {}
        self._accounts: dict[tuple[int, str, str], dict[str, Any]] = {}
        self._display: dict[tuple[int, str, str | None, str], dict[str, Any]] = {}
        self._hydrated: set[tuple[int, str]] = set()
        self._dirty: dict[tuple[int, str, str], Any] = {}
        self._last_written: dict[tuple[int, str, str], float] = {}
        self._persisted_windows: dict[tuple[int, str, str], str] = {}
        self._lock = threading.Lock()
        self._hydration_lock = threading.Lock()
        self._account_write_lock = threading.Lock()
        self.read_cache = UsageReadCache()

    def invalidate_read_cache(self, owner: str | None = None) -> None:
        if owner is None:
            self.read_cache.bump_all()
        else:
            self.read_cache.bump(owner)

    def _record_quota_tiers_best_effort(self, owner: str, now: float) -> None:
        if self.event_store is None:
            return
        try:
            self.overview(owner, now=now, include_marks=False, record_evidence=True)
        except Exception:
            _logger.exception("Recording quota tier changes failed for owner %s", owner)

    def context(self, conversation: Conversation, owner_hint: str | None = None) -> QuotaContext:
        from omnigent.server.routes.sessions.routes_peer import effective_owner_id

        host_id = conversation.host_id
        current = conversation
        seen = {current.id}
        for _ in range(64):
            parent_id = current.parent_conversation_id
            if parent_id is None or parent_id in seen:
                break
            seen.add(parent_id)
            parent = self.conversations.get_conversation(parent_id)
            if parent is None:
                break
            host_id = host_id or parent.host_id
            current = parent
        owner = (
            effective_owner_id(conversation, self.conversations, self.permissions)
            if self.permissions is not None
            else RESERVED_USER_LOCAL
        )
        effective_owner = owner or owner_hint or RESERVED_USER_LOCAL
        from omnigent.runtime.instruction_layers import quota_product_for_harness
        from omnigent.server.routes._sessions.helpers import (
            _resolve_harness_impl,
            _resolve_llm_model,
        )

        harness = _resolve_harness_impl(
            conversation,
            agent_store=self.agent_store,
            agent_cache=self.agent_cache,
            preserve_acp_namespace=True,
        )
        product = quota_product_for_harness(
            harness,
            host_capabilities=self._host_capabilities(effective_owner, host_id),
        )
        model = (
            conversation.reported_model
            or conversation.model_override
            or _resolve_llm_model(
                conversation, agent_store=self.agent_store, agent_cache=self.agent_cache
            )
        )
        if (
            product == "codex"
            and isinstance(conversation.model_override, str)
            and "/" in conversation.model_override
            and (not isinstance(model, str) or "/" not in model)
        ):
            model = conversation.model_override
        saved_pool: str | None = None
        saved_model: str | None = None
        slot_active = False
        if product == "codex":
            from omnigent.server.json_labels import decode_json_labels
            from omnigent.server.session_choice import CHOICE_LABEL, SLOT_LABEL

            record = decode_json_labels(conversation.labels, CHOICE_LABEL)
            if isinstance(record, dict):
                raw_saved_pool = record.get("pool")
                raw_saved_model = record.get("model")
                saved_pool = raw_saved_pool if isinstance(raw_saved_pool, str) else None
                saved_model = raw_saved_model if isinstance(raw_saved_model, str) else None
            slot_active = conversation.labels.get(SLOT_LABEL, "").startswith(
                ("queued@", "admitted@", "releasing@")
            )
        raw_provider_override = conversation.labels.get("omnigent.provider_override")
        provider_override = (
            raw_provider_override.strip()
            if isinstance(raw_provider_override, str) and raw_provider_override.strip()
            else None
        )
        return QuotaContext(
            effective_owner,
            host_id,
            conversation.agent_id,
            model,
            product,
            saved_pool=saved_pool,
            saved_model=saved_model,
            slot_active=slot_active,
            model_override=conversation.model_override,
            reported_model=conversation.reported_model,
            harness=harness,
            provider_override=provider_override,
        )

    def _host_capabilities(self, owner_id: str, host_id: str | None) -> tuple[str, ...]:
        if not host_id or self.host_registry is None:
            return ()
        conn = self.host_registry.get(host_id)
        if conn is None or (self.permissions is not None and conn.owner != owner_id):
            return ()
        caps = getattr(conn.hello, "capabilities", ()) or ()
        return tuple(cap for cap in caps if isinstance(cap, str))

    def _harness_products_for_host(self, owner_id: str, host_id: str | None) -> dict[str, str]:
        from omnigent.host.frames import CAP_AGY_ACP_PERMISSIONS_PREFIX

        result: dict[str, str] = {}
        for cap in self._host_capabilities(owner_id, host_id):
            if cap.startswith(CAP_AGY_ACP_PERMISSIONS_PREFIX):
                acp_harness = cap.removeprefix(CAP_AGY_ACP_PERMISSIONS_PREFIX)
                if acp_harness.startswith("acp:"):
                    result[acp_harness] = "antigravity"
        return result

    def _default_model_for_harness(
        self, owner_id: str, host_id: str | None, harness: str
    ) -> str | None:
        if self.preferences is None:
            return None
        from sqlalchemy.exc import SQLAlchemyError

        from omnigent.calling_defaults import _master_value, sdk_native_parent

        try:
            envelope = self.preferences.get(owner_id)
        except (SQLAlchemyError, ValueError):
            _logger.warning("Could not read calling_defaults preferences", exc_info=True)
            return None
        settings = envelope.get("settings") if isinstance(envelope, dict) else None
        master = settings.get("calling_defaults") if isinstance(settings, dict) else None
        if not isinstance(master, dict):
            return None
        candidates = [harness]
        parent = sdk_native_parent(harness)
        if parent and parent not in candidates:
            candidates.append(parent)
        for candidate in candidates:
            model, _ = _master_value(
                master, host_id, candidate, "model", lambda _: True, lambda v: v
            )
            if isinstance(model, str) and model.strip():
                return model.strip()
        return None

    def report(
        self,
        owner: str,
        host_id: str | None,
        product: str,
        snapshot: dict[str, Any],
        *,
        now: float | None = None,
    ) -> bool:
        now = time.time() if now is None else now
        accepted = self._store_snapshot(owner, host_id, product, snapshot, now=now)
        if accepted:
            self._note_display(owner, host_id, product, snapshot, now=now, project=True)
            if self.quota_closing_store is not None:
                self.quota_closing_store.record(
                    owner,
                    product,
                    _native_windows(snapshot, product),
                    observed_at=int(snapshot["captured_at"]),
                    source="native",
                )
            self.invalidate_read_cache(owner)
            self._record_quota_tiers_best_effort(owner, now)
        return accepted

    def _store_snapshot(
        self,
        owner: str,
        host_id: str | None,
        product: str,
        snapshot: dict[str, Any],
        *,
        now: float,
    ) -> bool:
        if not accept_snapshot(snapshot.get("captured_at"), now=now):
            return False
        key = (current_workspace_id(), owner, host_id, product)
        with self._lock:
            # Retain stale source identity so it remains unknown, not source-less.
            previous = self._snapshots.get(key)
            if previous is None or snapshot["captured_at"] >= previous["captured_at"]:
                self._snapshots[key] = snapshot
        return True

    def report_claude(self, conversation: Conversation, snapshot: dict[str, Any] | None) -> None:
        if snapshot is None or str(snapshot.get("provider", "")).lower() != "claude":
            return
        context = self.context(conversation)
        self.report(context.owner_id, context.host_id, "claude", snapshot)

    def report_pi(self, conversation: Conversation, snapshot: dict[str, Any] | None) -> None:
        """Keep a Pi provider's reported allowance separate from CLI subscriptions."""
        context = self.context(conversation)
        if snapshot is None:
            with self._lock:
                self._snapshots.pop(
                    (current_workspace_id(), context.owner_id, context.host_id, "pi"), None
                )
            self.invalidate_read_cache(context.owner_id)
            return
        self.report(context.owner_id, context.host_id, "pi", snapshot)

    def note_reading(
        self,
        owner: str,
        host_id: str,
        product: str,
        snapshot: dict[str, Any],
        *,
        now: float | None = None,
    ) -> None:
        """Retain a native reading for display without extending routing after disconnect."""
        now = time.time() if now is None else now
        if accept_snapshot(snapshot.get("captured_at"), now=now):
            self._note_display(owner, host_id, product, snapshot, now=now, project=False)

    def note_claude_usage(
        self,
        owner: str,
        host_id: str,
        claude_usage: dict[str, Any],
        *,
        now: float | None = None,
    ) -> None:
        """Store opt-in host Claude probe in its host-scoped native display slot."""
        report = UsageReport.model_validate(claude_usage)
        captured = time.time() if now is None else now
        windows = report.windows if report.status == "available" else ()
        snapshot = {
            "captured_at": captured,
            "display_name": report.display_name or "claude",
            "pinned_period": report.pinned_window,
            "windows": [
                {
                    "id": window.id,
                    "label": window.label or window.id,
                    "kind": window.kind,
                    "duration_mins": window.window_minutes,
                    "used_percent": window.percent_used,
                    "resets_at": window.resets_at,
                    "used_value": window.used_value,
                    "limit_value": window.limit_value,
                    **({"unit": window.unit} if window.unit is not None else {}),
                    **({"models": list(window.models)} if window.models is not None else {}),
                }
                for window in windows
            ],
        }
        self._note_display(owner, host_id, "claude", snapshot, now=captured, project=False)

    def note_antigravity_usage(
        self, owner: str, host_id: str, buckets: AntigravityUsageBuckets
    ) -> None:
        """Store each official bucket in its own display slot for this authenticated host."""
        now = time.time()
        changed = False
        with self._lock:
            for bucket, label, windows in (
                ("gemini", "Gemini", buckets.gemini),
                ("claude-gpt", "Claude/GPT", buckets.claude_gpt),
            ):
                if self._note_display_locked(
                    owner,
                    host_id,
                    f"antigravity:{bucket}",
                    {
                        "captured_at": now,
                        "display_name": f"Antigravity ({label})",
                        "windows": [
                            {
                                "id": label,
                                "label": label,
                                "kind": "session" if label == "5h" else "weekly",
                                "duration_mins": 300 if label == "5h" else 10080,
                                "used_percent": window.percent_used,
                                "resets_at": window.resets_at,
                            }
                            for label, window in windows.items()
                        ],
                    },
                    now=now,
                    project=False,
                    replace_empty=True,
                ):
                    changed = True
        if changed:
            self.invalidate_read_cache(owner)

    def _note_display(
        self,
        owner: str,
        host_id: str | None,
        product: str,
        snapshot: dict[str, Any],
        *,
        now: float,
        project: bool,
    ) -> None:
        with self._lock:
            changed = self._note_display_locked(
                owner,
                host_id,
                product,
                snapshot,
                now=now,
                project=project,
            )
        if changed:
            self.invalidate_read_cache(owner)

    def _note_display_locked(
        self,
        owner: str,
        host_id: str | None,
        product: str,
        snapshot: dict[str, Any],
        *,
        now: float,
        project: bool,
        replace_empty: bool = False,
    ) -> bool:
        key = (current_workspace_id(), owner, host_id, product)
        captured = float(snapshot["captured_at"])
        previous = self._display.get(key)
        if previous is not None and captured < float(previous.get("last_attempt_at") or 0):
            return False
        windows = _native_windows(snapshot, product)
        if windows or replace_empty:
            marks = dict((previous or {}).get("reset_marks") or {})
            for window in windows:
                span = window_start(window, now)
                if span is not None:
                    start, length = span
                    marks[window.id] = next_mark(marks.get(window.id), start, length)
            record = {
                "schema_version": 1,
                "snapshot": deepcopy(snapshot),
                "product": product,
                "host_id": host_id,
                "project_snapshot": project,
                "read_at": captured,
                "reserve_read_at": _reserve_read_at(previous or {}, captured, now),
                "last_attempt_at": captured,
                "last_attempt_status": "available",
                "fresh_until": snapshot.get("fresh_until"),
                "pinned_window": snapshot.get("pinned_period")
                or (previous or {}).get("pinned_window"),
                "reset_marks": marks,
                "report_log": list((previous or {}).get("report_log") or []),
            }
            if previous is not None and isinstance(previous.get("last_windows"), dict):
                record["last_windows"] = deepcopy(previous["last_windows"])
            elif (
                previous is not None
                and isinstance(previous.get("snapshot"), dict)
                and isinstance(previous.get("read_at"), (int, float))
                and not isinstance(previous.get("read_at"), bool)
            ):
                prev_native = _map_native_weekly_window(
                    _native_windows(previous["snapshot"], product), product, "7d"
                )
                _record_last_windows(record, prev_native, float(previous["read_at"]), now)
            _record_last_windows(
                record, _map_native_weekly_window(windows, product, "7d"), captured, now
            )
        else:
            record = deepcopy(previous) or {
                "schema_version": 1,
                "snapshot": None,
                "product": product,
                "host_id": host_id,
                "project_snapshot": project,
                "read_at": None,
                "fresh_until": None,
                "pinned_window": None,
                "reset_marks": {},
                "report_log": [],
            }
            record["last_attempt_at"] = captured
            record["last_attempt_status"] = "unavailable"
        self._display[key] = record
        if project:
            record["routing_snapshot"] = deepcopy(snapshot)
            record["project_snapshot"] = True
        else:
            record["routing_snapshot"] = deepcopy((previous or {}).get("routing_snapshot"))
            record["project_snapshot"] = record["routing_snapshot"] is not None
        self._dirty[(key[0], owner, self._agent_key(product, host_id))] = record
        return True

    @staticmethod
    def _agent_key(product: str, host_id: str | None) -> str:
        return f"usage.agent.{product}.{host_id or 'global'}"

    @staticmethod
    def _account_key(account_id: str) -> str:
        return f"usage.account.{account_id}"

    def _persist_account_merged(
        self, owner: str, storage_key: str, record: dict[str, Any]
    ) -> dict[str, Any]:
        store = self.snapshot_store
        if store is None:
            return record
        upsert = getattr(store, "upsert", None)
        if callable(upsert):
            stored, _ = cast(
                "tuple[dict[str, Any] | None, bool]",
                upsert(
                    owner,
                    storage_key,
                    lambda existing: _merge_account_records(record, existing),
                ),
            )
            return stored if isinstance(stored, dict) else record
        store.write(owner, storage_key, record)
        return record

    def report_account(
        self,
        owner: str,
        account_id: str,
        report: UsageReport | UsageReportV2,
        *,
        now: float | None = None,
        event: dict[str, Any] | None = None,
        source: str | None = None,
    ) -> WriteOutcome | None:
        # Serialize source replacements without holding the native reading
        # cache's lock during database I/O.
        with self._account_write_lock:
            self._hydrate(owner, required=True)
            if report.activity is not None:
                key = (current_workspace_id(), owner, account_id)
                with self._lock:
                    record = self._accounts.get(key, {})
                    if record.get("activity_writer") == "otlp":
                        self._append_log(owner, record, "writer_conflict", time.time())
                        self._dirty[(key[0], owner, self._account_key(account_id))] = record
                        raise UsageWriterConflictError(
                            "writer_conflict: account uses OTLP activity"
                        )
            if isinstance(report, UsageReportV2):
                claim = report.pool_relation
                if claim is not None and self.pool_store is None:
                    raise UsagePoolRelationError("pool relations are not configured")
                store = self.hours_store or self.pool_store or self.snapshot_store

                def apply(
                    session: Session | None,
                ) -> tuple[WriteOutcome, dict[str, Any], dict[str, Any] | None]:
                    if session is not None:
                        require_active_account(session, owner)
                    if claim is not None:
                        assert self.pool_store is not None and session is not None
                        self.pool_store.write_in_session(
                            session,
                            owner,
                            account_id,
                            claim,
                            display_name=report.display_name or claim.pool_id,
                            known_parents=self._pool_relation_parents(owner),
                        )
                    stored_previous: dict[str, Any] | None = None
                    if self.snapshot_store is not None and isinstance(session, Session):
                        from sqlalchemy import LargeBinary, select, type_coerce

                        from omnigent.db.compression import decode
                        from omnigent.db.db_models import SqlPreference

                        raw_row = session.scalar(
                            select(type_coerce(SqlPreference.value, LargeBinary))
                            .where(
                                SqlPreference.workspace_id == current_workspace_id(),
                                SqlPreference.user_id == owner,
                                SqlPreference.key == self._account_key(account_id),
                            )
                            .with_for_update()
                        )
                        if raw_row is not None:
                            text = decode(raw_row, max_decoded_bytes=4 * 1024 * 1024)
                            parsed = json.loads(text or "")
                            if isinstance(parsed, dict):
                                stored_previous = parsed
                    result = self._report_account_v2(
                        owner,
                        account_id,
                        report,
                        now=now,
                        event=event,
                        source=source,
                        session=session,
                        stored_previous=stored_previous,
                    )
                    if self.snapshot_store is not None:
                        assert session is not None
                        account_key = self._account_key(account_id)
                        if stored_previous is not None:
                            self.snapshot_store.write_in_session(
                                session, owner, account_key, result[1]
                            )
                        else:
                            from sqlalchemy import LargeBinary, select, type_coerce
                            from sqlalchemy.dialects.mysql import insert as mysql_insert
                            from sqlalchemy.dialects.postgresql import insert as pg_insert
                            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

                            from omnigent.db.compression import decode
                            from omnigent.db.db_models import SqlPreference

                            values = {
                                "workspace_id": current_workspace_id(),
                                "user_id": owner,
                                "key": account_key,
                                "value": "{}",
                            }
                            dialect = session.get_bind().dialect.name
                            if dialect == "mysql":
                                insert_stmt = (
                                    mysql_insert(SqlPreference)
                                    .values(**values)
                                    .prefix_with("IGNORE")
                                )
                            elif dialect == "sqlite":
                                insert_stmt = (
                                    sqlite_insert(SqlPreference)
                                    .values(**values)
                                    .on_conflict_do_nothing(
                                        index_elements=["workspace_id", "user_id", "key"]
                                    )
                                )
                            else:
                                insert_stmt = (
                                    pg_insert(SqlPreference)
                                    .values(**values)
                                    .on_conflict_do_nothing(
                                        index_elements=["workspace_id", "user_id", "key"]
                                    )
                                )
                            insert_res = session.execute(insert_stmt)
                            if getattr(insert_res, "rowcount", None) == 1:
                                self.snapshot_store.write_in_session(
                                    session, owner, account_key, result[1]
                                )
                            else:
                                winner_raw = session.scalar(
                                    select(type_coerce(SqlPreference.value, LargeBinary))
                                    .where(
                                        SqlPreference.workspace_id == current_workspace_id(),
                                        SqlPreference.user_id == owner,
                                        SqlPreference.key == account_key,
                                    )
                                    .with_for_update()
                                )
                                if winner_raw is not None:
                                    winner_text = decode(
                                        winner_raw, max_decoded_bytes=4 * 1024 * 1024
                                    )
                                    winner_parsed = json.loads(winner_text or "")
                                    if isinstance(winner_parsed, dict):
                                        merged_rec = _merge_account_records(
                                            result[1], winner_parsed
                                        )
                                        if merged_rec is not None:
                                            self.snapshot_store.write_in_session(
                                                session, owner, account_key, merged_rec
                                            )
                                            result = (result[0], merged_rec, result[2])
                    if self.quota_closing_store is not None and report.status == "available":
                        assert session is not None
                        retirements = result[1].get("quota_lockout_retirements") or {}
                        self.quota_closing_store.record_in_session(
                            session,
                            owner,
                            account_id,
                            [
                                window
                                for window in report.windows
                                if not _replays_retired_lockout(
                                    window, float(report.observed_at), retirements
                                )
                            ],
                            observed_at=int(report.observed_at),
                            source=report.source or source,
                            polling_seconds=report.polling_seconds,
                        )
                    return result

                try:
                    if store is None:
                        outcome, record, snapshot = apply(None)
                    else:
                        outcome, record, snapshot = run_write_transaction(
                            store._write_session(), "report_usage_account", apply
                        )
                except IntegrityError as exc:
                    if claim is None:
                        raise
                    raise UsagePoolConflictError(
                        "pool relation conflicts with another report"
                    ) from exc
                key = (current_workspace_id(), owner, account_id)
                with self._lock:
                    previous = self._accounts.get(key) or {}
                    self._accounts[key] = record
                    self._dirty[(key[0], owner, self._account_key(account_id))] = record
                    if snapshot is not None:
                        windows_host = _windows_host_id(record)
                        self._reselect_account_projection(
                            (key[0], owner, windows_host, record["product"]),
                            previous.get("routing_snapshot"),
                            snapshot,
                        )
                if snapshot is not None:
                    self._store_snapshot(
                        owner,
                        _windows_host_id(record),
                        record["product"],
                        snapshot,
                        now=time.time() if now is None else now,
                    )
            else:
                outcome = None
                windows = self._report_account(owner, account_id, report, now=now)
                if self.quota_closing_store is not None and report.status == "available":
                    self.quota_closing_store.record(
                        owner,
                        account_id,
                        windows,
                        observed_at=int(report.observed_at),
                        source=source,
                        polling_seconds=report.polling_seconds,
                    )
                if event:
                    key = (current_workspace_id(), owner, account_id)
                    with self._lock:
                        record = self._accounts[key]
                        self._append_log(
                            owner, record, "cloudevent", float(report.observed_at), **event
                        )
                        record["source"] = event["source"][:64]
                        record["source_at"] = report.observed_at
            if not isinstance(report, UsageReportV2) and self.snapshot_store is not None:
                key = (current_workspace_id(), owner, account_id)
                storage_key = self._account_key(account_id)
                if callable(getattr(self.snapshot_store, "upsert", None)):
                    with self._lock:
                        record = deepcopy(self._accounts[key])
                    committed = self._persist_account_merged(owner, storage_key, record)
                    with self._lock:
                        self._accounts[key] = committed
                        self._dirty[(key[0], owner, storage_key)] = committed
                elif report.activity is not None:
                    with self._lock:
                        record = deepcopy(self._accounts[key])
                    self.snapshot_store.write(owner, storage_key, record)
        self.invalidate_read_cache(owner)
        self._record_quota_tiers_best_effort(owner, time.time() if now is None else now)
        return outcome

    def managed_external_sessions(self, owner: str, session_ids: set[str]) -> set[str]:
        """Resolve one export's distinct session ids within its owner's scope."""
        return {
            conv.external_session_id
            for conv in self.conversations.find_conversations_by_external_session_ids(session_ids)
            if conv.external_session_id is not None and self.context(conv).owner_id == owner
        }

    def _pool_relation_parents(self, owner: str) -> set[str]:
        """Owner accounts already known, so a parent link can be proven first."""
        workspace = current_workspace_id()
        with self._lock:
            return {key[2] for key in self._accounts if key[:2] == (workspace, owner)}

    def _check_new_account_limit(self, scope: tuple[int, str], now: float) -> None:
        # Call with the account write lock and snapshot lock held. Existing accounts
        # always get to refresh, even if other accounts have filled the active slots.
        scope_records = {
            key[2]: record for key, record in self._accounts.items() if key[:2] == scope
        }
        limit = max_active_usage_accounts()
        active = sum(_record_is_active(scope_records, aid, now) for aid in scope_records)
        if active >= limit:
            raise UsageAccountLimitError(f"at most {limit} active usage accounts per owner")

    def _check_account_group_hierarchy(
        self, scope: tuple[int, str], group_id: str, group: AccountGroupSection
    ) -> None:
        if any(
            member.account_id == group_id or member.inline_id == group_id
            for member in group.members
        ):
            raise UsageAccountGroupError("account_group cannot include itself")
        with self._lock:
            children_of: dict[str, list[str]] = {}
            for key, rec in self._accounts.items():
                if key[:2] != scope:
                    continue
                raw_group = (rec.get("report") or {}).get("account_group")
                if isinstance(raw_group, dict):
                    children_of[key[2]] = [
                        member["account_id"]
                        for member in raw_group.get("members") or []
                        if isinstance(member, dict) and isinstance(member.get("account_id"), str)
                    ]
        children_of[group_id] = [
            member.account_id for member in group.members if member.account_id is not None
        ]
        group_nodes = set(children_of)
        depths: dict[str, int] = {}
        visiting: set[str] = set()

        def group_depth(node: str) -> int:
            if node in depths:
                return depths[node]
            if node in visiting:
                raise UsageAccountGroupError("account_group cannot contain a cycle")
            visiting.add(node)
            child_depth = max(
                (group_depth(child) for child in children_of[node] if child in group_nodes),
                default=0,
            )
            visiting.remove(node)
            depths[node] = 1 + child_depth
            return depths[node]

        for node in group_nodes:
            if group_depth(node) > 2:
                raise UsageAccountGroupError("account_group nesting cannot exceed depth 2")

    def _check_route_claim_uniqueness(
        self,
        scope: tuple[int, str],
        account_id: str,
        claim: RouteClaim,
        publisher: str | None,
        now: float,
    ) -> None:
        if claim.models:
            return
        target_hosts = tuple(
            sorted(set(([claim.host_id] if claim.host_id else []) + list(claim.host_ids)))
        )
        target_sig = (
            claim.product,
            target_hosts,
            claim.endpoint,
            tuple(sorted(set(claim.model_prefixes))),
        )
        with self._lock:
            for key, rec in self._accounts.items():
                if (
                    key[:2] != scope
                    or key[2] == account_id
                    or _record_is_archived(rec)
                    or _silent_account(rec, now)
                ):
                    continue
                other_route = (rec.get("report") or {}).get("route")
                if not isinstance(other_route, dict):
                    continue
                other_section = (rec.get("sections") or {}).get("route") or {}
                other_fresh_until = other_section.get("fresh_until")
                if (
                    other_section.get("cleared")
                    or not isinstance(other_fresh_until, (int, float))
                    or isinstance(other_fresh_until, bool)
                    or now > float(other_fresh_until)
                ):
                    continue
                other_source = (
                    other_section["source"] if "source" in other_section else rec.get("source")
                )
                if other_source != publisher or other_route.get("models"):
                    continue
                raw_other_hosts = list(other_route.get("host_ids") or ())
                if isinstance(other_route.get("host_id"), str):
                    raw_other_hosts.append(other_route["host_id"])
                other_sig = (
                    other_route.get("product"),
                    tuple(sorted(set(raw_other_hosts))),
                    other_route.get("endpoint"),
                    tuple(sorted(set(other_route.get("model_prefixes") or ()))),
                )
                if other_sig == target_sig:
                    raise UsageAccountGroupError(
                        "duplicate catch-all bucket for the same route and publisher"
                    )

    def note_otlp_issue(
        self, owner: str, account_id: str, kind: str, *, metric: str | None = None
    ) -> None:
        """Keep bounded, body-free OTLP diagnostics on the account's Issues."""
        self._hydrate(owner, required=True)
        key = (current_workspace_id(), owner, account_id)
        now = time.time()
        with self._account_write_lock, self._lock:
            record: dict[str, Any] | None = self._accounts.get(key)
            if record is None:
                self._check_new_account_limit(key[:2], now)
                record = {"schema_version": 1, "account_id": account_id, "report_log": []}
            record.setdefault("first_seen_at", _first_account_observation(record, now))
            if not any(
                entry["kind"] == kind
                and entry.get("metric") == metric
                and int(entry["at"] // 86400) == int(now // 86400)
                for entry in record.get("report_log", [])
            ):
                self._append_log(owner, record, kind, now, metric=metric)
            self._accounts[key] = record
            self._dirty[(key[0], owner, self._account_key(account_id))] = record

    def add_otlp(self, owner: str, delta: UsageDelta) -> None:
        """Claim the additive writer under the same lock as report/import writes."""
        from omnigent.harness_plugins import native_agents

        with self._account_write_lock:
            if delta.account in {agent.key for agent in native_agents()}:
                raise UsageWriterConflictError("OTLP cannot write a native product account")
            if self.hours_store is None:
                raise RuntimeError("Usage hours storage unavailable")
            self._hydrate(owner, required=True)
            key = (current_workspace_id(), owner, delta.account)
            now = time.time()
            with self._lock:
                previous = self._accounts.get(key)
                if previous is None:
                    self._check_new_account_limit(key[:2], now)
                record = deepcopy(previous) or {
                    "schema_version": 1,
                    "account_id": delta.account,
                    "report_log": [],
                }
            if record.get("activity_writer") != "otlp" and (
                record.get("has_activity") or self.hours_store.has_activity(owner, delta.account)
            ):
                with self._lock:
                    self._append_log(owner, record, "writer_conflict", time.time())
                    self._accounts[key] = record
                    self._dirty[(key[0], owner, self._account_key(delta.account))] = record
                raise UsageWriterConflictError(
                    "writer_conflict: account uses report/import activity"
                )
            source_type = (record.get("report") or {}).get("source_type")
            basis = delta.basis
            if source_type == "metered":
                basis = "metered"
            elif source_type == "subscription":
                basis = "list"
            record.setdefault("first_seen_at", _first_account_observation(record, now))
            record.update(has_activity=True, activity_writer="otlp")
            # OTLP can backfill old buckets. Only mark the reading current
            # when its own hour is current, and keep the last accepted reading.
            observed = min(now, delta.hour)
            if observed >= float(record.get("read_at") or 0):
                record.update(
                    read_at=observed, last_attempt_at=observed, last_attempt_status="available"
                )
            if record.get("report") is None:
                record["report"] = UsageReportV2(
                    schema_version=2, observed_at=now, source="otlp"
                ).stored()
            self.hours_store.add_activity(
                owner,
                delta.account,
                delta.hour,
                delta.model,
                delta.host,
                basis,
                delta.priced,
                delta.buckets,
                delta.requests,
                delta.failed,
                delta.cost,
                account_record=record if self.snapshot_store is not None else None,
                agent=delta.agent,
            )
            with self._lock:
                self._accounts[key] = record
                self._dirty[(key[0], owner, self._account_key(delta.account))] = record

    def _report_account_v2(
        self,
        owner: str,
        account_id: str,
        report: UsageReportV2,
        *,
        now: float | None,
        event: dict[str, Any] | None,
        source: str | None,
        session: Session | None,
        stored_previous: dict[str, Any] | None = None,
    ) -> tuple[WriteOutcome, dict[str, Any], dict[str, Any] | None]:
        effective_parent = report.parent_account_id or (
            report.pool_relation.parent_account_id if report.pool_relation is not None else None
        )
        if effective_parent is not None:
            if effective_parent == account_id:
                raise UsagePoolRelationError("account cannot attach to itself as parent")
            with self._lock:
                workspace = current_workspace_id()
                owner_accounts = {
                    k[2]: r for k, r in self._accounts.items() if k[:2] == (workspace, owner)
                }
            if (
                report.parent_account_id is not None
                and report.parent_account_id not in owner_accounts
            ):
                raise UsagePoolRelationError(
                    "parent_account_id must name an existing owner account"
                )
            seen_parents = {account_id}
            cursor: str | None = effective_parent
            while cursor is not None:
                if cursor in seen_parents:
                    raise UsagePoolRelationError("parent_account_id cannot form a cycle")
                seen_parents.add(cursor)
                cursor_rec = owner_accounts.get(cursor)
                cursor = _record_parent_account_id(cursor_rec) if cursor_rec is not None else None
        outcome = WriteOutcome()
        now = time.time() if now is None else now
        self._hydrate(owner)
        key = (current_workspace_id(), owner, account_id)
        observed = float(report.observed_at)
        with self._lock:
            previous = _merge_account_records(self._accounts.get(key), stored_previous)
            was_archived = previous is not None and _record_is_archived(previous)
            if (
                (previous is None or was_archived)
                and report.status != "archived"
                and not _report_is_windowless_attachment(report)
            ):
                self._check_new_account_limit(key[:2], now)
        record = previous or {"schema_version": 1, "account_id": account_id, "report_log": []}
        prev_rel = (record.get("report") or {}).get("pool_relation")
        if (
            report.parent_account_id is not None
            and report.pool_relation is None
            and isinstance(prev_rel, dict)
            and prev_rel.get("parent_account_id") != report.parent_account_id
        ):
            raise UsagePoolRelationError("parent_account_id must match stored pool_relation")
        record.setdefault("first_seen_at", _first_account_observation(record, observed))
        record.setdefault(
            "activity_schema_version", (record.get("report") or {}).get("schema_version", 1)
        )
        older_report = previous is not None and observed < float(
            previous.get("last_report_at") or previous.get("last_attempt_at") or 0
        )
        record["last_report_at"] = max(
            observed, float(record.get("last_report_at") or record.get("last_attempt_at") or 0)
        )
        stored = dict(record.get("report") or {})
        # Activity lives in usage_hours; old v1 payloads need not satisfy v2 validation.
        stored.pop("activity", None)
        stored.update(schema_version=2)
        stored["observed_at"] = max(observed, float(stored.get("observed_at") or 0))
        fields = report.model_fields_set
        # Keep presentation metadata outside the replaceable v1 report body.
        if "compact_label" in fields and not older_report:
            record["compact_label"] = (report.compact_label or "").strip() or None
        data = report.model_dump(mode="json")
        for name in fields - {
            "compact_label",
            "windows",
            "balances",
            "activity",
            "status",
            "observed_at",
            "fresh_until",
            "quota_lockout_retirement",
            "account_group",
            "route",
            "pool_admission",
        }:
            if name not in {"pool_relation", "parent_account_id"} or data[name] is not None:
                stored[name] = data[name]
        record["product"] = stored.get("product") or record.get("product")
        if record["product"] is None:
            from omnigent.harness_plugins import native_agents

            if account_id in {agent.key for agent in native_agents()}:
                record["product"] = account_id
        previous_host = record.get("host_id")
        if older_report and previous_host is not None:
            stored["host_id"] = previous_host
            record["host_id"] = previous_host
        else:
            record["host_id"] = stored.get("host_id") or previous_host
        explicit_source = report.source or (event or {}).get("source")
        effective_source = explicit_source or record.get("source") or source
        publisher_source = explicit_source or source
        explicit_publisher = str(publisher_source)[:64] if publisher_source is not None else None
        if effective_source is not None and (not older_report or record.get("source") is None):
            record["source"] = str(effective_source)[:64]
            record["source_at"] = observed
            stored["source"] = record["source"]
        elif record.get("source") is not None:
            stored["source"] = record["source"]
        source = effective_source
        reading_sections = fields & {"windows", "balances"}
        if report.status == "unavailable" and not reading_sections:
            reading_sections = {"windows", "balances"}
        sections = dict(record.get("sections") or {})
        windows_section_touched = False
        windows_current_write = False
        group_section_touched = False
        group_current_write = False
        # Old accounts already have a windows reading, predating section metadata.
        sections.setdefault(
            "windows",
            {
                name: record.get(name)
                for name in ("read_at", "fresh_until", "last_attempt_at", "last_attempt_status")
            },
        )
        for section in sections.values():
            if section.get("read_at") is not None:
                section.setdefault("host_id", previous_host)
        windows_changed = False
        windows_retracted = False
        windows_written: list[UsageWindow] = []
        if report.status == "unavailable":
            record["last_unavailable_at"] = max(
                float(record.get("last_unavailable_at") or 0.0), min(observed, now)
            )
        if report.status == "archived":
            if not older_report:
                record["archived_at"] = observed
                record["last_attempt_status"] = "archived"
                stored["status"] = "archived"
                self._append_log(owner, record, "archived", observed, session=session)
        elif report.status == "available" and _record_is_archived(record):
            if observed >= float(record.get("archived_at") or 0):
                record.pop("archived_at", None)
                record.pop("archived_reason", None)
                stored["status"] = "available"
        elif not _record_is_archived(record) and not older_report:
            stored["status"] = report.status
        if (previous is None or was_archived) and report.status != "archived":
            merged_candidate = {
                "report": stored,
                "sections": deepcopy(record.get("sections") or {}),
            }
            if not _record_is_windowless_attachment(merged_candidate):
                with self._lock:
                    self._check_new_account_limit(key[:2], now)

        for name in ("windows", "balances"):
            if report.status == "archived":
                continue
            if name not in reading_sections:
                continue
            section = dict(sections.get(name) or {})
            last_attempt = float(section.get("last_attempt_at") or 0)
            older = observed < last_attempt
            section_data = data[name]
            retired_window = None
            held: set[str] = set()
            if name == "windows" and report.status == "available":
                retirements = dict(record.get("quota_lockout_retirements") or {})
                held = {
                    window.id
                    for window in report.windows
                    if _replays_retired_lockout(window, observed, retirements)
                }
                retirement = report.quota_lockout_retirement
                if retirement is not None:
                    window_id = retirement.window_id
                    lockout = _lockout_publication(record, window_id, last_attempt)
                    published = float(retirement.published_at)
                    prior_publication, _ = _retirement_order(retirements.get(window_id))
                    if published <= max(lockout, prior_publication):
                        held.add(window_id)
                    else:
                        retirements[window_id] = {"published_at": published, "read_at": observed}
                        record["quota_lockout_retirements"] = retirements
                        if lockout:
                            retired_window = window_id
                after_fence = (
                    _post_fence_lockouts(record, report.windows, observed) if older else set()
                )
                windows_written = [
                    window
                    for window in report.windows
                    if window.id not in held
                    and (not older or window.id == retired_window or window.id in after_fence)
                ]
                if (held or older) and not windows_written:
                    outcome.older_sections.append(name)
                    continue
                if older or held:
                    section_data = _merge_window_readings(
                        record,
                        report.windows,
                        windows_written,
                        observed,
                        report.fresh_until,
                        preserve_previous=older,
                    )
                elif section_data:
                    record.pop("window_readings", None)
            elif older:
                outcome.older_sections.append(name)
                continue
            section.update(
                last_attempt_at=max(last_attempt, observed), last_attempt_status=report.status
            )
            if name == "windows":
                windows_section_touched = True
            if report.status == "available":
                if name == "windows" and not section_data and stored.get("windows"):
                    # Keep the last known windows (with their read_at) across an empty refresh.
                    section["last_attempt_status"] = "unavailable"
                    windows_retracted = True
                else:
                    if name == "windows":
                        _seed_last_windows_from_stored(
                            record,
                            (previous or {}).get("report"),
                            section.get("read_at"),
                            now,
                        )
                        if retired_window is not None:
                            (record.get("last_windows") or {}).pop(retired_window, None)
                    previous_reading = record if name == "windows" else section
                    section["reserve_read_at"] = _reserve_read_at(previous_reading, observed, now)
                    prev_read_at = _finite_number(section.get("read_at"))
                    prev_received = _finite_number(section.get("first_received_at"))
                    prev_fresh_until = _finite_number(section.get("fresh_until"))
                    is_win_replay = prev_read_at is not None and observed == prev_read_at
                    if is_win_replay:
                        win_received = prev_received
                        win_fresh_until = (
                            min(prev_fresh_until, float(report.fresh_until))
                            if prev_fresh_until is not None and report.fresh_until is not None
                            else (
                                prev_fresh_until
                                if prev_fresh_until is not None
                                else report.fresh_until
                            )
                        )
                    elif older:
                        win_received = prev_received
                        win_fresh_until = report.fresh_until
                    else:
                        win_received = now
                        win_fresh_until = report.fresh_until
                    # The stored report obeys the wire limit. Mixed projections can also
                    # contain independently accepted windows from a previous report.
                    stored[name] = section_data[:16] if name == "windows" else section_data
                    section.update(
                        read_at=observed,
                        fresh_until=win_fresh_until,
                        host_id=report.host_id or previous_host,
                    )
                    if win_received is not None:
                        section["first_received_at"] = win_received
                    else:
                        section.pop("first_received_at", None)
                    if name == "windows":
                        if explicit_publisher is not None:
                            section["source"] = explicit_publisher
                        else:
                            section.pop("source", None)
                        if not older and not held:
                            windows_current_write = True
            else:
                self._append_log(
                    owner, record, "read_failed", observed, section=name, session=session
                )
            sections[name] = section
            if name == "windows":
                windows_changed = True
                for field_name in (
                    "read_at",
                    "fresh_until",
                    "last_attempt_at",
                    "last_attempt_status",
                    "reserve_read_at",
                    "first_received_at",
                ):
                    if field_name in section:
                        record[field_name] = section[field_name]
                    elif field_name == "first_received_at":
                        record.pop("first_received_at", None)
        for name in ("account_group", "route"):
            if name not in fields:
                continue
            section = dict(sections.get(name) or {})
            last_attempt = float(section.get("last_attempt_at") or section.get("observed_at") or 0)
            is_older = (
                observed <= last_attempt if section.get("cleared") else observed < last_attempt
            )
            if is_older:
                outcome.older_sections.append(name)
                continue
            value = getattr(report, name)
            if value is None:
                stored.pop(name, None)
                sections[name] = {
                    "observed_at": observed,
                    "last_attempt_at": observed,
                    "first_received_at": now,
                    "cleared": True,
                }
                if name == "account_group":
                    group_section_touched = True
                continue
            is_replay = (not section.get("cleared")) and bool(section) and observed == last_attempt
            prev_recv = _finite_number(section.get("first_received_at"))
            if is_replay:
                first_received_at = prev_recv
            else:
                first_received_at = now
            evidence_base = (
                min(observed, first_received_at)
                if first_received_at is not None
                else min(observed, now)
            )
            section_fresh_until = (
                min(float(report.fresh_until), evidence_base + 600.0)
                if report.fresh_until is not None
                else evidence_base + 600.0
            )
            prev_sec_fresh_until = _finite_number(section.get("fresh_until"))
            if is_replay and prev_sec_fresh_until is not None:
                section_fresh_until = min(section_fresh_until, prev_sec_fresh_until)
            publisher = (
                str(publisher_source)[:64]
                if publisher_source is not None
                else section.get("source", source)
            )
            sec_entry: dict[str, Any] = {
                "observed_at": observed,
                "last_attempt_at": observed,
                "fresh_until": section_fresh_until,
                "host_id": report.host_id or previous_host,
                "source": publisher,
            }
            if first_received_at is not None:
                sec_entry["first_received_at"] = first_received_at
            if name == "account_group":
                assert isinstance(value, AccountGroupSection)
                self._check_account_group_hierarchy(key[:2], account_id, value)
                if explicit_publisher is not None:
                    sec_entry["explicit_source"] = explicit_publisher
                sections[name] = sec_entry
                group_section_touched = True
                group_current_write = True
            else:
                assert isinstance(value, RouteClaim)
                if now <= section_fresh_until:
                    self._check_route_claim_uniqueness(key[:2], account_id, value, publisher, now)
                sections[name] = sec_entry
            stored[name] = value.model_dump(mode="json", exclude_none=True)
        if windows_section_touched or group_section_touched:
            windows_section = sections.get("windows")
            group_section = sections.get("account_group")
            for marker_section in (windows_section, group_section):
                if isinstance(marker_section, dict):
                    marker_section.pop("with_group_at", None)
                    marker_section.pop("with_windows_at", None)
            if windows_current_write and group_current_write:
                if isinstance(windows_section, dict):
                    windows_section["with_group_at"] = observed
                if isinstance(group_section, dict):
                    group_section["with_windows_at"] = observed
        record["sections"] = sections
        stored.setdefault("windows", [])
        stored.setdefault("balances", [])
        if "pinned_window" in fields:
            record["pinned_window"] = report.pinned_window
        # A persisted pin may be temporarily absent from the latest window set.
        stored.pop("pinned_window", None)
        merged = UsageReportV2.model_validate(stored)
        if (
            report.activity is not None
            and report.status != "archived"
            and self.hours_store is not None
        ):
            entries = [
                entry.model_copy(update={"cost_basis": "list"})
                if "cost_basis" not in entry.model_fields_set
                and merged.source_type == "subscription"
                else entry
                for entry in report.activity
            ]
            assert session is not None
            written = self.hours_store.replace_rows_in_session(session, owner, account_id, entries)
            outcome.applied = written.applied
            outcome.held = written.held
            outcome.skipped = written.skipped
            outcome.warnings = written.warnings
            for entry in outcome.held:
                self._append_log(
                    owner,
                    record,
                    "lower_reread_held",
                    observed,
                    session=session,
                    **entry.model_dump(),
                )
            for entry in entries:
                if entry.correction and not entry.removed:
                    self._append_log(
                        owner,
                        record,
                        "correction",
                        observed,
                        hour=entry.hour,
                        source=source,
                        session=session,
                    )
            record["has_activity"] = True
            record["activity_writer"] = "report"
            record["activity_schema_version"] = 2
            if report.status == "available" and outcome.applied:
                rejected = {
                    (entry.hour, entry.host, entry.model, entry.cost_basis)
                    for entry in (*outcome.skipped, *outcome.held)
                }
                latest_hour = max(
                    (
                        entry.hour
                        for entry in entries
                        if not entry.removed
                        and entry.has_figures()
                        and (entry.hour, entry.host, entry.model, entry.cost_basis) not in rejected
                    ),
                    default=0,
                )
                # A report can upload old rows or coverage gaps with today's envelope clock.
                record["last_activity_read_at"] = max(
                    float(record.get("last_activity_read_at") or 0),
                    min(latest_hour, observed, now),
                )
        marks = dict(record.get("reset_marks") or {})
        if windows_changed and report.status == "available" and not windows_retracted:
            for window in windows_written:
                span = window_start(window, now)
                if span is not None:
                    marks[window.id] = next_mark(marks.get(window.id), *span)
            if windows_written:
                _record_fenced_observations(record, windows_written, observed)
                _record_last_windows(
                    record, windows_written, observed, now, lockout_publication=True
                )
        record["reset_marks"] = marks
        record["report"] = merged.stored()
        if event:
            self._append_log(owner, record, "cloudevent", observed, session=session, **event)
        snapshot = None
        if windows_changed and record.get("product"):
            windows = (
                _account_windows(record, merged)
                if report.status == "available" and not windows_retracted
                else []
            )
            snapshot = _account_routing_snapshot(
                record, merged.display_name or account_id, observed, report.fresh_until, windows
            )
            record["routing_snapshot"] = deepcopy(snapshot)
        elif "pinned_window" in fields and isinstance(record.get("routing_snapshot"), dict):
            snapshot = deepcopy(record["routing_snapshot"])
            snapshot["pinned_period"] = record.get("pinned_window")
            record["routing_snapshot"] = deepcopy(snapshot)
        return outcome, record, snapshot

    def _report_account(
        self,
        owner: str,
        account_id: str,
        report: UsageReport,
        *,
        now: float | None = None,
    ) -> list[UsageWindow]:
        now = time.time() if now is None else now
        self._hydrate(owner)
        from omnigent.harness_plugins import native_agents

        key = (current_workspace_id(), owner, account_id)
        observed = float(report.observed_at)
        snapshot: dict[str, Any] | None = None
        with self._lock:
            previous = self._accounts.get(key) or {}
            retirements = previous.get("quota_lockout_retirements") or {}
            held = {
                window.id
                for window in report.windows
                if _replays_retired_lockout(window, observed, retirements)
            }
            windows_written = [window for window in report.windows if window.id not in held]
            last_report = float(
                previous.get("last_report_at") or previous.get("last_attempt_at") or 0
            )
            older = observed < last_report
            if older:
                allowed = (
                    _post_fence_lockouts(previous, windows_written, observed)
                    if report.status == "available"
                    else set()
                )
                if not allowed:
                    return windows_written
                windows_written = [window for window in windows_written if window.id in allowed]
            if not previous:
                self._check_new_account_limit(key[:2], now)
        if (
            not older
            and report.status == "available"
            and report.activity is not None
            and self.hours_store is not None
        ):
            self.hours_store.replace_activity(owner, account_id, report.activity)
        with self._lock:
            # report_account holds the account write lock across the history write above.
            record = deepcopy(previous) or {
                "schema_version": 1,
                "account_id": account_id,
                "report": None,
                "product": None,
                "host_id": None,
                "read_at": None,
                "fresh_until": None,
                "pinned_window": None,
                "reset_marks": {},
                "report_log": [],
            }
            record.setdefault("first_seen_at", _first_account_observation(record, observed))
            product = (
                (report.product if not older else None)
                or previous.get("product")
                or (account_id if account_id in {agent.key for agent in native_agents()} else None)
            )
            host_id = (
                report.host_id
                if not older and report.host_id is not None
                else previous.get("host_id")
            )
            record["product"] = product
            record["host_id"] = host_id
            windows_retracted = False
            projected_windows = report.windows
            windows_held = report.status == "available" and bool(held) and not windows_written
            if not older and (not windows_held or report.activity is not None):
                record["last_report_at"] = observed
            if report.status == "available":
                if not older and report.activity is not None and self.hours_store is not None:
                    record["has_activity"] = True
                    record["activity_schema_version"] = 1
                    record["activity_writer"] = "report"
                    latest_hour = max(
                        (
                            entry.hour
                            for entry in report.activity
                            if now - _ACCOUNT_SILENCE_SECONDS <= entry.hour <= now
                            and (
                                entry.tokens is not None
                                or entry.requests is not None
                                or entry.failed is not None
                                or entry.cost_usd is not None
                                or entry.reasons
                            )
                        ),
                        default=0,
                    )
                    record["last_activity_read_at"] = max(
                        float(record.get("last_activity_read_at") or 0), min(latest_hour, observed)
                    )
                if (
                    not older
                    and report.pinned_window is not None
                    and report.pinned_window not in held
                ):
                    record["pinned_window"] = report.pinned_window
                previous_report = previous.get("report") or {}
                previous_windows = previous_report.get("windows") or []
                if not report.windows and previous_windows:
                    # Keep stored windows and their read_at across an empty refresh, while
                    # still applying incoming report metadata (e.g. display_name).
                    updated_report = report.stored()
                    updated_report["windows"] = deepcopy(previous_windows)
                    for section_name in ("account_group", "route"):
                        if section_name in previous_report:
                            updated_report[section_name] = deepcopy(previous_report[section_name])
                    record["report"] = updated_report
                    windows_retracted = True
                elif not windows_held:
                    updated_report = dict(previous_report) if older else report.stored()
                    for section_name in ("account_group", "route"):
                        if section_name in previous_report:
                            updated_report.setdefault(
                                section_name, deepcopy(previous_report[section_name])
                            )
                    if older or held:
                        effective_windows = _merge_window_readings(
                            record,
                            report.windows,
                            windows_written,
                            observed,
                            report.fresh_until,
                            preserve_previous=older,
                        )
                        projected_windows = [
                            UsageWindow.model_validate(w) for w in effective_windows
                        ]
                        updated_report["windows"] = effective_windows[:16]
                        if older or report.pinned_window in held:
                            updated_report.pop("pinned_window", None)
                    else:
                        record.pop("window_readings", None)
                    _seed_last_windows_from_stored(
                        record,
                        previous_report,
                        previous.get("read_at"),
                        now,
                    )
                    prev_read_at = _finite_number(previous.get("read_at"))
                    prev_received = _finite_number(previous.get("first_received_at"))
                    if prev_read_at is not None and observed == prev_read_at:
                        if prev_received is not None:
                            record["first_received_at"] = prev_received
                        else:
                            record.pop("first_received_at", None)
                    elif not older:
                        record["first_received_at"] = now
                    elif prev_received is not None:
                        record["first_received_at"] = prev_received
                    else:
                        record.pop("first_received_at", None)
                    record["report"] = updated_report
                    record["reserve_read_at"] = _reserve_read_at(record, observed, now)
                    record["read_at"] = observed
                    record["fresh_until"] = report.fresh_until
                    marks = dict(record.get("reset_marks") or {})
                    for window in windows_written:
                        span = window_start(window, now)
                        if span is not None:
                            start, length = span
                            marks[window.id] = next_mark(marks.get(window.id), start, length)
                    record["reset_marks"] = marks
                    if windows_written:
                        _record_fenced_observations(record, windows_written, observed)
                        _record_last_windows(
                            record, windows_written, observed, now, lockout_publication=older
                        )
            else:
                self._append_log(owner, record, "read_failed", observed)
            if not windows_held:
                record["last_attempt_at"] = max(
                    observed, float(previous.get("last_attempt_at") or 0)
                )
                record["last_attempt_status"] = (
                    "unavailable" if windows_retracted else report.status
                )
                preserved_sections = {
                    section_name: deepcopy(section_meta)
                    for section_name, section_meta in (previous.get("sections") or {}).items()
                    if older or section_name in ("account_group", "route")
                }
                record["sections"] = {
                    **preserved_sections,
                    "windows": {
                        "host_id": host_id,
                        **{
                            name: record.get(name)
                            for name in (
                                "read_at",
                                "fresh_until",
                                "last_attempt_at",
                                "last_attempt_status",
                            )
                        },
                        **(
                            {"first_received_at": record["first_received_at"]}
                            if "first_received_at" in record
                            else {}
                        ),
                    },
                }
                for section_name in ("account_group", "route"):
                    section_meta = record["sections"].get(section_name)
                    if isinstance(section_meta, dict):
                        section_meta.pop("with_group_at", None)
                        section_meta.pop("with_windows_at", None)
            self._accounts[key] = record
            self._dirty[(key[0], owner, self._account_key(account_id))] = record
            if product is not None and not windows_held:
                windows = (
                    []
                    if report.status == "unavailable" or windows_retracted
                    else projected_windows
                )
                snapshot = _account_routing_snapshot(
                    record,
                    report.display_name or account_id,
                    observed,
                    report.fresh_until if report.status == "available" else None,
                    windows,
                )
                record["routing_snapshot"] = deepcopy(snapshot)
                windows_host = _windows_host_id(record)
                self._reselect_account_projection(
                    (key[0], owner, windows_host, product),
                    previous.get("routing_snapshot"),
                    snapshot,
                )
        if product is not None and snapshot is not None:
            self._store_snapshot(owner, _windows_host_id(record), product, snapshot, now=now)
        return windows_written

    def _append_log(
        self,
        owner: str,
        record: dict[str, Any],
        kind: str,
        at: float,
        *,
        session: Session | None = None,
        emit_event: bool = True,
        **details: Any,
    ) -> None:
        entries = list(record.get("report_log") or [])
        if (
            not entries
            or entries[-1]["kind"] != kind
            or entries[-1]["at"] <= (record.get("read_at") or 0)
        ):
            _logger.warning("Usage source report: %s", kind)
        entries.append({"kind": kind, "at": at, **details})
        record["report_log"] = entries[-200:]
        if emit_event:
            self._emit_report_event(owner, record, entries[-1], session=session)

    def _emit_report_event(
        self,
        owner: str,
        record: dict[str, Any],
        entry: Mapping[str, Any],
        *,
        session: Session | None = None,
    ) -> None:
        if self.event_store is None:
            return
        event = report_log_event(record["account_id"], dict(entry))
        if event is None:
            return
        if session is None:
            self.event_store.insert_events(owner, [event])
        else:
            self.event_store.insert_events_in_session(session, owner, [event])

    def note_rejected(
        self,
        owner: str,
        account_id: str,
        *,
        now: float | None = None,
        format: str | None = None,
    ) -> None:
        with self._account_write_lock:
            self._note_rejected(owner, account_id, now=now, format=format)
        self.invalidate_read_cache(owner)

    def _note_rejected(
        self,
        owner: str,
        account_id: str,
        *,
        now: float | None,
        format: str | None,
    ) -> None:
        now = time.time() if now is None else now
        self._hydrate(owner, required=True)
        key = (current_workspace_id(), owner, account_id)
        with self._lock:
            previous = self._accounts.get(key)
            if previous is None:
                self._check_new_account_limit(key[:2], now)
            record = deepcopy(previous) or {
                "schema_version": 1,
                "account_id": account_id,
                "report": None,
                "product": None,
                "host_id": None,
                "read_at": None,
                "fresh_until": None,
                "pinned_window": None,
                "reset_marks": {},
                "report_log": [],
            }
            record.setdefault("first_seen_at", _first_account_observation(record, now))
            if format is None:
                self._append_log(owner, record, "rejected", now)
            else:
                self._append_log(owner, record, "import_rejected", now, format=format)
            self._accounts[key] = record
            self._dirty[(key[0], owner, self._account_key(account_id))] = record

    def archive_account(
        self,
        owner: str,
        account_id: str,
        *,
        reason: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Archive an account or retired card without deleting stored history."""
        with self._account_write_lock:
            self._hydrate(owner, required=True)
            key = (current_workspace_id(), owner, account_id)
            ts = time.time() if now is None else now
            with self._lock:
                existing = self._accounts.get(key)
                if existing is None:
                    return False
                record = deepcopy(existing)
            record["archived_at"] = ts
            if reason:
                record["archived_reason"] = reason[:128]
            record["last_attempt_status"] = "archived"
            stored = dict(record.get("report") or {"schema_version": 2, "observed_at": ts})
            stored["status"] = "archived"
            record["report"] = stored
            self._append_log(owner, record, "archived", ts, emit_event=False, reason=reason)
            if self.snapshot_store is not None:
                self.snapshot_store.write(owner, self._account_key(account_id), record)
            if record.get("report_log"):
                self._emit_report_event(owner, record, record["report_log"][-1])
            with self._lock:
                self._accounts[key] = record
                self._dirty[(key[0], owner, self._account_key(account_id))] = record
            self.invalidate_read_cache(owner)
            return True

    def delete_account(self, owner: str, account_id: str) -> bool:
        with self._account_write_lock:
            deleted = self._delete_account(owner, account_id)
        if deleted:
            self.invalidate_read_cache(owner)
        return deleted

    def _delete_account(self, owner: str, account_id: str) -> bool:
        self._hydrate(owner)
        key = (current_workspace_id(), owner, account_id)
        hours_store, requests_store = self.hours_store, self.requests_store
        deleted_requests = False

        def delete_requests() -> None:
            nonlocal deleted_requests
            # A retry of a failed batch must retain previously committed deletions.
            while requests_store is not None and requests_store.delete_account_batch(
                owner, account_id
            ):
                deleted_requests = True

        run_usage_cleanup(
            hours=lambda: hours_store.delete_account(owner, account_id) if hours_store else None,
            requests=delete_requests,
        )
        with self._lock:
            record = self._accounts.get(key)
            if record is None:
                return deleted_requests
            self._accounts.pop(key)
            self._dirty[(key[0], owner, self._account_key(account_id))] = _DELETE
            product = record.get("product")
            if isinstance(product, str):
                self._rebuild_projection(key[0], owner, _windows_host_id(record), product)
            return True

    def _rebuild_projection(
        self, workspace: int, owner: str, host_id: str | None, product: str
    ) -> None:
        candidates: list[dict[str, Any]] = []
        for key, record in self._accounts.items():
            if (
                key[:2] == (workspace, owner)
                and record.get("product") == product
                and _windows_host_id(record) == host_id
                and isinstance(record.get("routing_snapshot"), dict)
            ):
                candidates.append(record["routing_snapshot"])
        for key, record in self._display.items():
            if (
                key[:2] == (workspace, owner)
                and key[2] == host_id
                and key[3] == product
                and record.get("project_snapshot")
                and isinstance(record.get("routing_snapshot"), dict)
            ):
                candidates.append(record["routing_snapshot"])
        key = (workspace, owner, host_id, product)
        if candidates:
            self._snapshots[key] = deepcopy(
                max(candidates, key=lambda snapshot: snapshot["captured_at"])
            )
        else:
            self._snapshots.pop(key, None)

    def _reselect_account_projection(
        self,
        slot: tuple[int, str, str | None, str],
        previous: dict[str, Any] | None,
        snapshot: dict[str, Any],
    ) -> None:
        if (
            previous is not None
            and snapshot["captured_at"] < previous["captured_at"]
            and previous == self._snapshots.get(slot)
        ):
            # A partial update may retain older observations than the slot previously held.
            self._rebuild_projection(*slot)

    def quotas(
        self, context: QuotaContext, *, now: float | None = None
    ) -> tuple[QuotaTiers, dict[str, AgentQuota]]:
        return self._quotas(context, now=now)

    def _evaluate_product_snapshots(
        self,
        product: str,
        snapshots: list[dict[str, Any]],
        tiers: QuotaTiers,
        settings: Any,
        context: QuotaContext,
        model_groups: Any,
        now: float,
    ) -> tuple[AgentQuota, float]:
        fresh = [
            evaluated
            for snapshot in snapshots
            if (evaluated := _fresh_routing_snapshot(snapshot, now)) is not None
        ]
        newest = max(fresh or snapshots, key=lambda snapshot: snapshot["captured_at"])
        captured_at = float(newest["captured_at"])
        if product == "pi" and newest.get("scope") == "API rate limits":
            return rate_limit_quota(newest, now=now), captured_at
        if not fresh:
            return AgentQuota("unknown", None, None, (), reason="stale_report"), captured_at
        windows = (
            codex_windows(fresh_codex_rate_limits(newest, now=now), now=now)
            if product == "codex" and "limits" in newest
            else claude_windows(
                newest,
                now=now,
                normalize_claude_labels=str(newest.get("provider", "")).lower() == "claude",
            )
        )
        period = settings.quota_period(
            product,
            context.agent_id if context.product == product else None,
            context.model,
            groups=model_groups,
        ) or newest.get("pinned_period")
        quota = agent_quota(windows, tiers, now=now, deciding_period=period)
        if newest.get("windows") == []:
            quota = replace(quota, reason="empty_report")
        return quota, captured_at

    def _snapshot_quota_inputs(
        self,
        context: QuotaContext,
        *,
        all_hosts: bool = False,
    ) -> tuple[
        bool,
        Any,
        Any,
        QuotaTiers,
        dict[str, list[dict[str, Any]]],
        list[tuple[str, dict[str, Any]]],
        list[dict[str, Any]],
    ]:
        storage_available = self._hydrate(context.owner_id)
        settings = read_collab_settings(self.preferences, context.owner_id)
        from omnigent.server.model_resolution import read_provider_groups

        model_groups = read_provider_groups(self.preferences, context.owner_id)
        tiers = QuotaTiers(
            settings.quota_tight_below_pct,
            settings.quota_low_below_pct,
            settings.quota_floor_pct,
        )
        if not storage_available:
            return False, settings, model_groups, tiers, {}, [], []

        from omnigent.harness_plugins import native_agents

        workspace = current_workspace_id()
        candidates: dict[str, list[dict[str, Any]]] = {}
        accounts: list[tuple[str, dict[str, Any]]] = []
        native_codex_snapshots: list[dict[str, Any]] = []
        with self._lock:
            if all_hosts:
                for key, snapshot in self._snapshots.items():
                    if key[:2] == (workspace, context.owner_id):
                        candidates.setdefault(key[3], []).append(deepcopy(snapshot))
            else:
                for agent in native_agents():
                    for host in {None, context.host_id}:
                        snapshot = self._snapshots.get(
                            (workspace, context.owner_id, host, agent.key)
                        )
                        if snapshot is not None:
                            candidates.setdefault(agent.key, []).append(deepcopy(snapshot))
                # Only scoped routing needs these account copies. The all-hosts
                # overview takes its own snapshot including archived group members.
                for key, record in self._accounts.items():
                    if key[:2] != (workspace, context.owner_id) or _record_is_archived(record):
                        continue
                    section = (record.get("sections") or {}).get("windows") or {}
                    windows_host = section.get("host_id")
                    rec_host = (
                        windows_host
                        if isinstance(windows_host, str) and windows_host
                        else record.get("host_id")
                    )
                    if context.host_id is not None and rec_host not in {None, context.host_id}:
                        continue
                    accounts.append((key[2], deepcopy(record)))
            for key, record in self._display.items():
                if key[:2] != (workspace, context.owner_id):
                    continue
                if key[3] == "claude":
                    if all_hosts or (context.host_id is not None and key[2] == context.host_id):
                        snap = record.get("snapshot")
                        if isinstance(snap, dict) and isinstance(
                            snap.get("captured_at"), (int, float)
                        ):
                            candidates.setdefault("claude", []).append(deepcopy(snap))
                    continue
                if key[3] != "codex":
                    continue
                if not all_hosts and key[2] not in {None, context.host_id}:
                    continue
                snap = (
                    record.get("routing_snapshot")
                    if "routing_snapshot" in record
                    else record.get("snapshot")
                )
                if isinstance(snap, dict) and isinstance(snap.get("captured_at"), (int, float)):
                    native_codex_snapshots.append(deepcopy(snap))
                elif (
                    record.get("last_attempt_status") == "unavailable"
                    and isinstance(record.get("last_attempt_at"), (int, float))
                    and not isinstance(record.get("last_attempt_at"), bool)
                ):
                    native_codex_snapshots.append(
                        {"captured_at": float(record["last_attempt_at"]), "windows": []}
                    )
        if self.host_registry is not None and all_hosts:
            for live_host in self.host_registry.online_host_ids(workspace_id=workspace):
                conn = self.host_registry.get(live_host, workspace_id=workspace)
                if conn is not None and (
                    self.permissions is None or conn.owner == context.owner_id
                ):
                    native = conn.hello.codex_rate_limits
                    if native is not None:
                        candidates.setdefault("codex", []).append(native)
                        native_codex_snapshots.append(native)
        elif context.host_id and self.host_registry is not None:
            conn = self.host_registry.get(context.host_id)
            # The live tunnel already records its authenticated owner.
            if conn is not None and (self.permissions is None or conn.owner == context.owner_id):
                native = conn.hello.codex_rate_limits
                if native is not None:
                    candidates.setdefault("codex", []).append(native)
                    native_codex_snapshots.append(native)
        return (
            True,
            settings,
            model_groups,
            tiers,
            candidates,
            accounts,
            native_codex_snapshots,
        )

    def _quotas(
        self,
        context: QuotaContext,
        *,
        now: float | None = None,
        all_hosts: bool = False,
    ) -> tuple[QuotaTiers, dict[str, AgentQuota]]:
        now = time.time() if now is None else now
        tiers, result, _, _, _, _, _, _ = self._evaluate_scoped(
            context, now=now, all_hosts=all_hosts
        )
        return tiers, result

    def _evaluate_scoped(
        self,
        context: QuotaContext,
        *,
        now: float,
        all_hosts: bool = False,
    ) -> tuple[
        QuotaTiers,
        dict[str, AgentQuota],
        bool,
        Any,
        Any,
        list[tuple[str, dict[str, Any]]],
        AgentQuota | None,
        float | None,
    ]:
        from omnigent.harness_plugins import native_agents

        (
            storage_available,
            settings,
            model_groups,
            tiers,
            candidates,
            accounts,
            native_codex_snapshots,
        ) = self._snapshot_quota_inputs(context, all_hosts=all_hosts)
        if not storage_available:
            return (
                tiers,
                {
                    agent.key: AgentQuota("unknown", None, None, (), reason="storage_unavailable")
                    for agent in native_agents()
                },
                False,
                settings,
                model_groups,
                [],
                None,
                None,
            )

        result: dict[str, AgentQuota] = {}
        for product, snapshots in candidates.items():
            quota, _ = self._evaluate_product_snapshots(
                product, snapshots, tiers, settings, context, model_groups, now
            )
            result[product] = quota
        raw_native_codex: AgentQuota | None = None
        raw_native_codex_ts: float | None = None
        if native_codex_snapshots:
            raw_native_codex, raw_native_codex_ts = self._evaluate_product_snapshots(
                "codex", native_codex_snapshots, tiers, settings, context, model_groups, now
            )

        if not all_hosts and context.product == "codex":
            choice = settings.session_choice
            if choice.codex_route_pools:
                default_pool, catalog = self._codex_route_pools_info(
                    context,
                    choice,
                    tiers,
                    settings,
                    model_groups,
                    now,
                    accounts=accounts,
                    storage_available=True,
                    raw_native_codex=raw_native_codex,
                    raw_native_codex_ts=raw_native_codex_ts,
                )
                active_pool = self._resolve_session_codex_pool(
                    context, choice, model_groups, default_pool
                )
                if active_pool is None:
                    result["codex"] = AgentQuota("unknown", None, None, (), reason="no_report")
                elif active_pool in catalog:
                    pool_quota, _, has_source = catalog[active_pool]
                    if active_pool != default_pool or has_source or "codex" in result:
                        result["codex"] = pool_quota
                else:
                    pool_quota, _ = self._pool_agent_quota(
                        context.host_id,
                        active_pool,
                        tiers,
                        settings,
                        model_groups,
                        now,
                        accounts=accounts,
                        raw_native_codex=raw_native_codex,
                        raw_native_codex_ts=raw_native_codex_ts,
                        allow_native_codex=False,
                        context=context,
                    )
                    result["codex"] = pool_quota
            else:
                from omnigent.models.model_reference import canonical_pool

                default_pool, native_codex_pool = self._codex_official_pool(
                    choice, model_groups, accounts
                )
                active_pool = self._resolve_session_codex_pool(
                    context, choice, model_groups, default_pool
                )
                has_explicit_pool = context.pool is not None or context.saved_pool is not None
                has_routed_model = any(
                    isinstance(pin, str) and "/" in pin
                    for pin in (
                        context.model_override,
                        context.saved_model,
                        context.model,
                        context.reported_model,
                    )
                )
                if active_pool is None:
                    result["codex"] = AgentQuota("unknown", None, None, (), reason="no_report")
                elif (
                    has_explicit_pool
                    or active_pool != default_pool
                    or any(
                        canonical_pool(aid, model_groups) == active_pool
                        and _has_active_account_group(rec) is not None
                        for aid, rec in accounts
                    )
                ):
                    pool_quota, _ = self._pool_agent_quota(
                        context.host_id,
                        active_pool,
                        tiers,
                        settings,
                        model_groups,
                        now,
                        accounts=accounts,
                        raw_native_codex=raw_native_codex,
                        raw_native_codex_ts=raw_native_codex_ts,
                        allow_native_codex=(
                            not has_routed_model
                            and native_codex_pool is not None
                            and active_pool == native_codex_pool
                        ),
                        context=context,
                    )
                    result["codex"] = pool_quota
        return (
            tiers,
            result,
            True,
            settings,
            model_groups,
            accounts,
            raw_native_codex,
            raw_native_codex_ts,
        )

    @staticmethod
    def _codex_official_pool(
        choice: Any,
        model_groups: Any,
        accounts: Sequence[tuple[str, dict[str, Any]]],
    ) -> tuple[str, str]:
        from omnigent.models.model_reference import canonical_pool

        external_pools = {
            canonical_pool(raw_pool, model_groups)
            for route, raw_pool in choice.codex_route_pools.items()
            if route != "official"
        }
        if "official" in choice.codex_route_pools:
            official_pool = canonical_pool(choice.codex_route_pools["official"], model_groups)
            return official_pool, official_pool
        unmapped_codex = list(
            dict.fromkeys(
                canonical_pool(account_id, model_groups)
                for account_id, record in accounts
                if record.get("product") == "codex"
                and canonical_pool(account_id, model_groups) not in external_pools
            )
        )
        if len(unmapped_codex) == 1:
            return unmapped_codex[0], unmapped_codex[0]
        if not unmapped_codex and "codex" not in external_pools:
            return "codex", "codex"
        taken = external_pools | {
            canonical_pool(account_id, model_groups) for account_id, _ in accounts
        }
        candidate = "native:codex"
        suffix = 2
        while candidate in taken:
            candidate = f"native:codex:{suffix}"
            suffix += 1
        return candidate, candidate

    def _resolve_session_codex_pool(
        self,
        context: QuotaContext,
        choice: Any,
        model_groups: Any,
        default_pool: str,
    ) -> str | None:
        from omnigent.models.model_reference import canonical_model, canonical_pool
        from omnigent.runtime.instruction_layers import quota_product_for_harness
        from omnigent.server.routes._sessions.helpers import _resolve_harness_impl
        from omnigent.server.session_choice import codex_route_pool

        if context.pool is not None:
            return canonical_pool(context.pool, model_groups)

        def _is_routed(pin: str | None) -> bool:
            if not isinstance(pin, str) or not pin.strip():
                return False
            route, sep, name = pin.strip().partition("/")
            return bool(sep and route and name)

        active_routed = next(
            (
                pin.strip()
                for pin in (context.model_override, context.model, context.reported_model)
                if isinstance(pin, str) and _is_routed(pin)
            ),
            None,
        )
        if (
            isinstance(context.saved_pool, str)
            and context.slot_active
            and (context.model_override is None or context.model_override == context.saved_model)
            and (active_routed is None or active_routed == context.saved_model)
        ):
            return canonical_pool(context.saved_pool, model_groups)
        if active_routed is not None:
            mapped = codex_route_pool(choice, active_routed, "codex", model_groups)
            if mapped is not None:
                return mapped
            if isinstance(context.saved_pool, str) and active_routed == context.saved_model:
                return canonical_pool(context.saved_pool, model_groups)
            return None
        mapped_saved = codex_route_pool(choice, context.saved_model, "codex", model_groups)
        if mapped_saved is not None:
            return mapped_saved
        if isinstance(context.saved_pool, str):
            return canonical_pool(context.saved_pool, model_groups)
        if _is_routed(context.saved_model):
            return None
        effective_model = (
            context.model
            if context.model is not None
            else context.reported_model or context.model_override
        )
        scoped_links = []
        if context.host_id and context.host_id in choice.hosts:
            host_map = choice.hosts[context.host_id]
            for work_type in choice.work_types:
                for tier in host_map.get(work_type.id, ()):
                    for row in tier:
                        scoped_links.extend(row.links)
        for preset in choice.presets:
            scoped_links.extend(preset.links)
        matches = []
        link_products: dict[str, str | None] = {}
        for link in scoped_links:
            if link.agent_id not in link_products:
                probe = Conversation(
                    id="",
                    created_at=0,
                    updated_at=0,
                    root_conversation_id="",
                    agent_id=link.agent_id,
                )
                link_products[link.agent_id] = quota_product_for_harness(
                    _resolve_harness_impl(
                        probe,
                        agent_store=self.agent_store,
                        agent_cache=self.agent_cache,
                        preserve_acp_namespace=True,
                    )
                ) or quota_product_for_harness(link.agent_id)
            if link_products[link.agent_id] == "codex" and (
                canonical_model(link.model or "", model_groups)
                == canonical_model(effective_model or "", model_groups)
            ):
                matches.append(link)
        own_metered = next(
            (
                link
                for link in matches
                if link.agent_id == context.agent_id and (link._bound_pool or link.meter)
            ),
            None,
        )
        has_own = any(link.agent_id == context.agent_id for link in matches)
        chosen = own_metered or (
            None
            if has_own
            else next((link for link in matches if link._bound_pool or link.meter), None)
        )
        if chosen is not None:
            pool_name = chosen._bound_pool or chosen.meter
            assert pool_name is not None
            return canonical_pool(pool_name, model_groups)
        return default_pool

    def _pool_agent_quota(
        self,
        host_id: str | None,
        pool_id: str,
        tiers: QuotaTiers,
        settings: Any,
        model_groups: Any,
        now: float,
        *,
        accounts: Sequence[tuple[str, dict[str, Any]]],
        raw_native_codex: AgentQuota | None = None,
        raw_native_codex_ts: float | None = None,
        allow_native_codex: bool = False,
        context: QuotaContext | None = None,
    ) -> tuple[AgentQuota, bool]:
        from omnigent.models.model_reference import canonical_pool

        matching: list[tuple[int, float, str, dict[str, Any]]] = []
        for account_id, record in accounts:
            if canonical_pool(account_id, model_groups) == pool_id and (
                not _silent_account(record, now) or _has_active_account_group(record) is not None
            ):
                rec_host = record.get("host_id")
                host_rank = 1 if host_id is not None and rec_host == host_id else 0
                matching.append((host_rank, _account_sort_ts(record), account_id, record))
        if not matching:
            if allow_native_codex and raw_native_codex is not None:
                return raw_native_codex, True
            return AgentQuota("unknown", None, None, (), reason="no_report"), False
        _, _, matched_id, record = max(matching, key=lambda item: (item[0], item[1]))
        if _has_active_account_group(record) is not None and context is not None:
            group_view = self.resolve_quota_view(context.owner_id, matched_id, None, now)
            if group_view is not None:
                source_ts = float(
                    group_view.read_at
                    if group_view.read_at is not None
                    else _account_sort_ts(record)
                )
                if (
                    allow_native_codex
                    and record.get("product") == "codex"
                    and raw_native_codex is not None
                    and raw_native_codex.reason != "no_report"
                    and raw_native_codex_ts is not None
                    and raw_native_codex_ts > source_ts
                ):
                    return raw_native_codex, True
                if group_view.state == "disabled":
                    return AgentQuota("unknown", None, None, (), reason="no_report"), False
                return _agent_quota_from_view(group_view), True
        if (
            allow_native_codex
            and record.get("product") == "codex"
            and raw_native_codex is not None
            and raw_native_codex.reason != "no_report"
            and raw_native_codex_ts is not None
            and raw_native_codex_ts > float(record.get("read_at") or 0)
        ):
            return raw_native_codex, True
        raw = record.get("report")
        report = parse_usage_report(raw) if raw is not None else None
        windows = _account_windows(record, report)
        windows = self._staggered_krill_windows(record, windows, accounts, now)
        freshness = self._freshness(record, now)
        fresh = freshness == "fresh"
        product = record.get("product") if isinstance(record.get("product"), str) else None
        deciding = (
            settings.quota_period(
                product,
                context.agent_id if context and context.product == product else None,
                context.model if context else None,
                groups=model_groups,
            )
            if product
            else None
        ) or record.get("pinned_window")
        _, quota = self._window_views(
            windows, fresh, now, tiers, deciding, readings=record.get("window_readings")
        )
        status = record.get("last_attempt_status")
        if record.get("read_at") is None and status is None:
            return AgentQuota("unknown", None, None, (), reason="no_report"), False
        if status == "unavailable":
            return AgentQuota("unknown", None, None, (), reason="empty_report"), True
        if not fresh:
            return AgentQuota("unknown", None, None, (), reason="stale_report"), True
        if not windows:
            return replace(quota, state="unknown", reason="empty_report"), True
        return quota, True

    def _codex_route_pools_info(
        self,
        context: QuotaContext,
        choice: Any,
        tiers: QuotaTiers,
        settings: Any,
        model_groups: Any,
        now: float,
        *,
        accounts: Sequence[tuple[str, dict[str, Any]]],
        storage_available: bool = True,
        raw_native_codex: AgentQuota | None = None,
        raw_native_codex_ts: float | None = None,
    ) -> tuple[str, dict[str, tuple[AgentQuota, list[str], bool]]]:
        from omnigent.models.model_reference import canonical_pool

        pool_routes: dict[str, list[str]] = {}
        for route, raw_pool in sorted(choice.codex_route_pools.items()):
            pool_id = canonical_pool(raw_pool, model_groups)
            pool_routes.setdefault(pool_id, []).append(route)
        default_pool, native_codex_pool = self._codex_official_pool(choice, model_groups, accounts)
        pool_routes.setdefault(default_pool, [])
        if not storage_available:
            unavailable = AgentQuota("unknown", None, None, (), reason="storage_unavailable")
            return default_pool, {
                pool_id: (unavailable, pool_routes[pool_id], True)
                for pool_id in sorted(pool_routes)
            }
        catalog: dict[str, tuple[AgentQuota, list[str], bool]] = {}
        for pool_id in sorted(pool_routes):
            pool_quota, has_source = self._pool_agent_quota(
                context.host_id,
                pool_id,
                tiers,
                settings,
                model_groups,
                now,
                accounts=accounts,
                raw_native_codex=raw_native_codex,
                raw_native_codex_ts=raw_native_codex_ts,
                allow_native_codex=(
                    native_codex_pool is not None and pool_id == native_codex_pool
                ),
                context=context,
            )
            catalog[pool_id] = (pool_quota, pool_routes[pool_id], has_source)
        return default_pool, catalog

    @staticmethod
    def _provider_window_labels(window: UsageWindow | UsageWindowView) -> tuple[str, str]:
        minutes = window.window_minutes
        wid = window.id.strip().lower()
        if window.kind != "weekly_model":
            if (minutes is not None and abs(minutes - 300) <= 15) or (
                minutes is None and window.kind == "session" and wid in {"5h", "session"}
            ):
                return "5h", "5 hour"
            if (minutes is not None and abs(minutes - 10_080) <= 504) or (
                minutes is None and window.kind == "weekly" and wid in {"7d", "w", "weekly"}
            ):
                return "w", "weekly"
            if (minutes is not None and abs(minutes - 43_200) <= 2160) or (
                minutes is None and window.kind == "monthly" and wid in {"30d", "m", "monthly"}
            ):
                return "m", "monthly"
            if (minutes is not None and abs(minutes - 1440) <= 72) or (
                minutes is None and window.kind == "daily" and wid in {"1d", "24h", "d", "daily"}
            ):
                return "d", "daily"
        raw = (window.label or window.id).strip()
        return raw[:16], raw[:64]

    def _provider_usage_limits_from_view(
        self,
        account_id: str,
        pool_id: str,
        view: UsageAccountView,
        *,
        now: float,
    ) -> dict[str, Any] | None:
        if view.freshness != "fresh" or view.state in {"unknown", "disabled"}:
            return None
        if view.read_at is None or view.read_at <= 0:
            return None
        windows: list[dict[str, Any]] = []
        used_labels: set[str] = set()
        included_reads: list[float] = []
        for window in view.windows:
            if len(windows) >= 8:
                break
            if window._is_fresh is False or window.past_reset:
                continue
            if window.resets_at is not None and float(window.resets_at) <= now:
                continue
            if window.percent_used is not None:
                used_percent = float(window.percent_used)
            elif window.remaining_pct is not None:
                used_percent = min(100.0, max(0.0, 100.0 - float(window.remaining_pct)))
            elif (
                window.used_value is not None
                and window.limit_value is not None
                and window.limit_value > 0
            ):
                used_percent = min(
                    100.0, max(0.0, float(window.used_value) / float(window.limit_value) * 100.0)
                )
            else:
                continue
            label, aria_label = self._provider_window_labels(window)
            if label in used_labels:
                fallback = window.id.strip()[:16]
                if not fallback or fallback in used_labels:
                    continue
                label = fallback
                aria_label = (window.label or window.id).strip()[:64] or label
            if not label or not aria_label:
                continue
            used_labels.add(label)
            entry: dict[str, Any] = {
                "label": label,
                "aria_label": aria_label,
                "used_percent": used_percent,
            }
            if (
                isinstance(window.window_minutes, int)
                and not isinstance(window.window_minutes, bool)
                and window.window_minutes > 0
            ):
                entry["duration_mins"] = window.window_minutes
            if (
                window.resets_at is not None
                and isinstance(window.resets_at, (int, float))
                and not isinstance(window.resets_at, bool)
                and int(window.resets_at) > 0
            ):
                entry["resets_at"] = int(window.resets_at)
            measured_at = window._read_at if window._read_at is not None else view.read_at
            if view.product == "antigravity" and view.group:
                deadlines = (
                    measured_at + 3600,
                    window._fresh_until,
                    view.group._router_fresh_until,
                )
                entry["fresh_until"] = min(
                    deadline for deadline in deadlines if deadline is not None
                )
                if entry["fresh_until"] <= now:
                    continue
            windows.append(entry)
            included_reads.append(measured_at)
        if not windows:
            return None
        scope = ((view.display_name or account_id).strip() or account_id)[:64]
        return {
            "provider": "Codex",
            "scope": scope,
            "pool": pool_id[:64],
            "captured_at": int(max(included_reads)),
            "windows": windows,
        }

    def _provider_usage_limits_from_account(
        self,
        account_id: str,
        pool_id: str,
        record: dict[str, Any],
        *,
        accounts: Sequence[tuple[str, dict[str, Any]]],
        now: float,
    ) -> dict[str, Any] | None:
        if self._freshness(record, now) != "fresh":
            return None
        read_at = record.get("read_at")
        if not isinstance(read_at, (int, float)) or isinstance(read_at, bool) or read_at <= 0:
            return None
        raw = record.get("report")
        if raw is None:
            return None
        try:
            report = parse_usage_report(raw)
        except ValidationError:
            return None
        windows: list[dict[str, Any]] = []
        used_labels: set[str] = set()
        readings = record.get("window_readings") or {}
        included_reads: list[float] = []
        account_windows = _account_windows(record, report)
        for window in self._staggered_krill_windows(record, account_windows, accounts, now):
            if len(windows) >= 8:
                break
            measured = readings.get(window.id)
            if measured is not None and not _window_reading_fresh(measured, now):
                continue
            if window.resets_at is not None and float(window.resets_at) <= now:
                continue
            if window.percent_used is not None:
                used_percent = float(window.percent_used)
            elif (
                window.used_value is not None
                and window.limit_value is not None
                and window.limit_value > 0
            ):
                used_percent = min(
                    100.0, max(0.0, float(window.used_value) / float(window.limit_value) * 100.0)
                )
            else:
                continue
            label, aria_label = self._provider_window_labels(window)
            if label in used_labels:
                fallback = window.id.strip()[:16]
                if not fallback or fallback in used_labels:
                    continue
                label = fallback
                aria_label = (window.label or window.id).strip()[:64] or label
            if not label or not aria_label:
                continue
            used_labels.add(label)
            entry: dict[str, Any] = {
                "label": label,
                "aria_label": aria_label,
                "used_percent": used_percent,
            }
            if (
                isinstance(window.window_minutes, int)
                and not isinstance(window.window_minutes, bool)
                and window.window_minutes > 0
            ):
                entry["duration_mins"] = window.window_minutes
            if (
                window.resets_at is not None
                and isinstance(window.resets_at, (int, float))
                and not isinstance(window.resets_at, bool)
                and int(window.resets_at) > 0
            ):
                entry["resets_at"] = int(window.resets_at)
            windows.append(entry)
            included_reads.append(measured["captured_at"] if measured is not None else read_at)
        if not windows:
            return None
        scope = ((report.display_name or account_id).strip() or account_id)[:64]
        return {
            "provider": "Codex",
            "scope": scope,
            "pool": pool_id[:64],
            "captured_at": int(max(included_reads)),
            "windows": windows,
        }

    def ag_session_member(
        self, conversation: Conversation, requester: str | None, now: float
    ) -> UsageAccountView | None:
        from omnigent.server.ag_admission import bound_member, launch_matches
        from omnigent.server.session_choice_runtime import choice_record

        record = choice_record(conversation)
        checks = record.get("legacyChecks") if record else None
        binding = checks.get("agMember") if isinstance(checks, dict) else None
        if not isinstance(binding, dict) or binding.get("pool") not in ("gemini", "claude-gpt"):
            return None
        if not launch_matches(conversation, binding.get("id")):
            return None
        context = self.context(conversation)
        if (
            context.product != "antigravity"
            or not context.host_id
            or (requester or RESERVED_USER_LOCAL) != context.owner_id
            or context.model_override != binding.get("model")
        ):
            return None
        view = self.resolve_quota_view(
            context.owner_id,
            binding["pool"],
            None,
            now,
            host_id=context.host_id,
            product="antigravity",
            model=context.model_override,
            is_launcher=True,
        )
        return bound_member(record, view, now)

    def ag_provider_limits(
        self, conversation: Conversation, requester: str | None
    ) -> dict[str, Any] | None:
        now = time.time()
        member = self.ag_session_member(conversation, requester, now)
        if member is None:
            return None
        snapshot = self._provider_usage_limits_from_view(member.id, member.id, member, now=now)
        return {**snapshot, "provider": "Antigravity"} if snapshot else None

    def codex_rate_limits_for_session(
        self,
        *,
        owner_id: str,
        host_id: str,
        conversation: Conversation | None = None,
        model: str | None = None,
        native_snapshot: dict[str, Any] | None = None,
        completion_observations: CompletionObservationIndex | None = None,
        expected_host: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Resolve Codex rate limits for one session's active route pool."""
        from omnigent.models.model_reference import canonical_pool

        now = time.time() if now is None else now
        fresh_native = fresh_codex_rate_limits(native_snapshot, now=now)
        clean_model = model.strip() if isinstance(model, str) and model.strip() else None
        resolved_host_id: str | None = host_id
        stored_context: QuotaContext | None = None
        if conversation is not None:
            context = self.context(conversation, owner_hint=owner_id)
            if context.product != "codex":
                return {"rate_limits": None, "provider_usage_limits": None, "pool": None}
            resolved_host_id = context.host_id
            if context.host_id is not None and context.host_id != host_id:
                return {"rate_limits": None, "provider_usage_limits": None, "pool": None}
            if context.host_id is None:
                context = replace(context, host_id=host_id)
            stored_context = context
            if clean_model is not None:
                route, sep, name = clean_model.partition("/")
                clean_is_routed = bool(sep and route and name)
                if clean_is_routed:
                    context = replace(context, model=clean_model, model_override=clean_model)
                elif not context.model or (
                    context.model_override is None and context.reported_model is None
                ):
                    context = replace(context, model=clean_model)
        else:
            context = QuotaContext(owner_id, host_id, model=clean_model, product="codex")

        if conversation is not None and completion_observations is not None:
            assert stored_context is not None
            return self._codex_completion_limits(
                context=stored_context,
                owner_id=owner_id,
                host_id=host_id,
                resolved_host_id=resolved_host_id,
                conversation=conversation,
                clean_model=clean_model,
                completion_observations=completion_observations,
                expected_host=expected_host,
                now=now,
            )

        (
            storage_available,
            settings,
            model_groups,
            _tiers,
            _candidates,
            accounts,
            _native_codex,
        ) = self._snapshot_quota_inputs(context, all_hosts=False)
        if not storage_available:
            return {"rate_limits": None, "provider_usage_limits": None, "pool": None}

        choice = settings.session_choice
        default_pool, native_codex_pool = self._codex_official_pool(choice, model_groups, accounts)
        active_pool = self._resolve_session_codex_pool(context, choice, model_groups, default_pool)
        if active_pool is None:
            return {"rate_limits": None, "provider_usage_limits": None, "pool": None}

        has_routed_model = any(
            isinstance(pin, str) and "/" in pin
            for pin in (
                context.model_override,
                context.saved_model,
                context.model,
                context.reported_model,
            )
        )
        allow_native_codex = (
            native_codex_pool is not None
            and active_pool == native_codex_pool
            and (bool(choice.codex_route_pools) or not has_routed_model)
        )

        matching: list[tuple[int, float, str, dict[str, Any]]] = []
        for account_id, record in accounts:
            if canonical_pool(account_id, model_groups) == active_pool and (
                not _silent_account(record, now) or _has_active_account_group(record) is not None
            ):
                rec_host = record.get("host_id")
                host_rank = 1 if context.host_id is not None and rec_host == context.host_id else 0
                matching.append((host_rank, _account_sort_ts(record), account_id, record))

        reported_limits: dict[str, Any] | None = None
        reported_ts = 0.0
        has_group_source = False
        group_order: dict[str, float] = {}
        if matching:
            _, _, matched_id, record = max(matching, key=lambda item: (item[0], item[1]))
            if (record.get("sections") or {}).get("account_group"):
                # Order membership separately from the selected member's window age.
                # Use the same scoped snapshot for both, even during a concurrent report.
                snapshot = self._resolve_quota_snapshot(
                    owner_id,
                    host_id=host_id,
                    now=now,
                    collab_settings=settings,
                    model_groups=model_groups,
                )
                record = {}
                # Shared visibility does not override the footer's window host
                # filter if a new report replaced the group during this read.
                if matched_id in (snapshot.visible_account_ids or ()) and _windows_host_id(
                    snapshot.raw_accounts[matched_id]
                ) in {None, host_id}:
                    record = snapshot.raw_accounts[matched_id]
                    group_section = (record.get("sections") or {}).get("account_group") or {}
                    observed = _finite_number(group_section.get("observed_at"))
                    if observed is not None:
                        group_order = {
                            "group_observed_at": observed,
                            "group_snapshot_at": snapshot.sampled_at,
                        }
                if record and matched_id in snapshot.group_decls:
                    has_group_source = True
                    group_view = self._resolve_from_snapshot(
                        snapshot, pool=matched_id, route=None, host_id=host_id
                    ).view
                    if group_view is not None and group_view.id == matched_id and group_view.group:
                        reported_limits = self._provider_usage_limits_from_view(
                            matched_id, active_pool, group_view, now=now
                        )
                        reported_ts = float(
                            group_view.read_at
                            if group_view.read_at is not None
                            else _account_sort_ts(record)
                        )
            if record and not has_group_source:
                reported_limits = self._provider_usage_limits_from_account(
                    matched_id,
                    active_pool,
                    record,
                    accounts=accounts,
                    now=now,
                )
                reported_ts = float(record.get("read_at") or 0)

        if allow_native_codex and fresh_native is not None:
            raw_native_ts = fresh_native.get("captured_at")
            native_ts = (
                float(raw_native_ts)
                if isinstance(raw_native_ts, (int, float)) and not isinstance(raw_native_ts, bool)
                else 0.0
            )
            if (reported_limits is not None and reported_ts > native_ts) or (
                has_group_source and reported_ts >= native_ts
            ):
                return {
                    "rate_limits": None,
                    "provider_usage_limits": reported_limits,
                    "pool": active_pool,
                    **group_order,
                }
            return {
                "rate_limits": fresh_native,
                "provider_usage_limits": None,
                "pool": active_pool,
                # Both winners must sort by the same group snapshot. Native
                # capture time only dates the windows, not the group choice.
                **group_order,
            }
        return {
            "rate_limits": None,
            "provider_usage_limits": reported_limits,
            "pool": active_pool,
            **group_order,
        }

    def payload(
        self,
        conversation: Conversation,
        *,
        requester_id: str | None = None,
        agent_store: AgentStore | None = None,
        agent_cache: AgentCache | None = None,
        choice_state: Any = None,
        running: Any = None,
        pool_state: Sequence[dict[str, Any]] | None = None,
        include_pool_state: bool = False,
    ) -> dict[str, Any]:
        from omnigent.harness_plugins import native_agents

        now = time.time()
        context = self.context(conversation)
        (
            tiers,
            quotas,
            storage_available,
            collab,
            groups,
            accounts,
            raw_native_codex,
            raw_native_codex_ts,
        ) = self._evaluate_scoped(context, now=now)
        # Missing reports are explicit at the API boundary; instruction lines
        # still enumerate only products with an actual source in this scope.
        missing = AgentQuota("unknown", None, None, (), reason="no_report")
        from omnigent.runtime.instruction_layers import quota_product_for_harness
        from omnigent.server.routes._sessions.helpers import _resolve_harness_impl
        from omnigent.server.session_choice import (
            ChoiceRequest,
            active_on,
            build_pool_state_summary,
            codex_route_pool,
            ordered_links,
            paused_summary,
            pool_of,
        )

        choice = collab.session_choice
        host_caps = self._host_capabilities(context.owner_id, context.host_id)
        host_row = (
            self.host_store.get_host(context.host_id)
            if self.host_store is not None and context.host_id
            else None
        )
        is_detail_visible = (
            requester_id is None
            or requester_id == context.owner_id
            or (host_row is not None and getattr(host_row, "user_id", None) == requester_id)
        )
        pools = []
        products: dict[str, str | None] = {}

        def _product_for(agent_id: str) -> str | None:
            if agent_id not in products:
                probe = Conversation(
                    id="",
                    created_at=0,
                    updated_at=0,
                    root_conversation_id="",
                    agent_id=agent_id,
                )
                products[agent_id] = quota_product_for_harness(
                    _resolve_harness_impl(
                        probe,
                        agent_store=agent_store,
                        agent_cache=agent_cache,
                        preserve_acp_namespace=True,
                    ),
                    host_capabilities=host_caps,
                )
            return products[agent_id]

        for link in ordered_links(choice):
            if link.meter:
                pools.append(link.meter)
                continue
            pools.append(pool_of(choice, link, _product_for(link.agent_id), groups))
        agents_payload: dict[str, dict[str, Any]] = {
            agent.key: asdict(quotas.get(agent.key, missing)) for agent in native_agents()
        }
        if context.product == "antigravity" and is_detail_visible:
            from omnigent.usage.ag_router import session_binding

            if session_binding(conversation.labels):
                member = self.ag_session_member(conversation, requester_id, now)
                agents_payload["antigravity"] = asdict(missing)
                if member and member.group:
                    agents_payload["antigravity"] = {
                        **asdict(_agent_quota_from_view(member)),
                        "pool": member.id,
                        "member": member.group.pick,
                        "scope": member.display_name,
                    }
        session_choice_payload: dict[str, Any] = {
            "enabled": active_on(choice, context.host_id or ""),
            "work_types": [work.id for work in choice.work_types],
            "pools": list(dict.fromkeys(pools)),
        }
        if (
            session_choice_payload["enabled"]
            and context.host_id
            and requester_id == context.owner_id
        ):
            for rule in choice.limit_rules:
                for scope in rule.scopes:
                    if scope.host is None or scope.host == context.host_id:
                        _product_for(scope.agent)
            paused_items, paused_agents = paused_summary(choice, context.host_id, products, groups)
            if paused_items:
                session_choice_payload["paused"] = paused_items
            if paused_agents:
                session_choice_payload["paused_agents"] = paused_agents
        if pool_state is not None:
            session_choice_payload["pool_state"] = [
                dict(entry) if is_detail_visible else {**entry, "group": None, "live_route": None}
                for entry in pool_state
            ]
        elif context.host_id and (include_pool_state or choice_state is not None):
            readings = self.pool_readings(
                QuotaContext(context.owner_id, context.host_id), now=now, record_evidence=False
            )
            if choice_state is not None and hasattr(choice_state, "quota_readings"):
                readings = choice_state.quota_readings(context.owner_id, readings, now, groups)
            floors = (
                self.preferences.choice_floor_off(context.owner_id)
                if self.preferences is not None
                else {}
            )
            pool_state_req = ChoiceRequest(
                owner=context.owner_id,
                host=context.host_id,
                products=products,
                provider_groups=groups,
                quota_tiers=tiers,
            )
            cooldowns_map = (
                choice_state.cooldowns_for(
                    context.owner_id, now, host=context.host_id, groups=groups
                )
                if choice_state is not None and hasattr(choice_state, "cooldowns_for")
                else {}
            )
            pool_admissions = (
                choice_state.pool_admission.active(context.owner_id, now, host=context.host_id)
                if choice_state is not None and hasattr(choice_state, "pool_admission")
                else ()
            )
            route_holds_active = (
                choice_state.route_holds.active_for(context.owner_id, now)
                if choice_state is not None and hasattr(choice_state, "route_holds")
                else ()
            )
            session_choice_payload["pool_state"] = [
                entry.payload()
                if is_detail_visible
                else {**entry.payload(), "group": None, "live_route": None}
                for entry in build_pool_state_summary(
                    choice,
                    pool_state_req,
                    readings,
                    running if running is not None else {},
                    floors,
                    cooldowns_map,
                    now=now,
                    pool_admissions=pool_admissions,
                    route_holds=route_holds_active,
                )
            ]
        payload: dict[str, Any] = {
            "tiers": asdict(tiers),
            "agents": agents_payload,
            "session_choice": session_choice_payload,
        }
        harness_products = self._harness_products_for_host(context.owner_id, context.host_id)
        if harness_products:
            payload["harness_products"] = harness_products
        if choice.codex_route_pools:
            default_pool, catalog = self._codex_route_pools_info(
                context,
                choice,
                tiers,
                collab,
                groups,
                now,
                accounts=accounts,
                storage_available=storage_available,
                raw_native_codex=raw_native_codex,
                raw_native_codex_ts=raw_native_codex_ts,
            )
            pools_payload = {
                pool_id: (
                    {**asdict(pool_quota), "routes": routes}
                    if is_detail_visible
                    else asdict(pool_quota)
                )
                for pool_id, (pool_quota, routes, _) in catalog.items()
            }
            active_codex_pool = (
                self._resolve_session_codex_pool(context, choice, groups, default_pool)
                if context.product == "codex"
                else default_pool
            )
            if active_codex_pool is None:
                active_codex_quota = (
                    AgentQuota("unknown", None, None, (), reason="storage_unavailable")
                    if not storage_available
                    else missing
                )
            elif active_codex_pool in catalog:
                active_codex_quota = catalog[active_codex_pool][0]
            else:
                active_codex_quota = quotas.get("codex", missing)
            agents_payload["codex"] = {
                **asdict(active_codex_quota),
                "pool": active_codex_pool,
                "pools": pools_payload,
            }
            harnesses_payload: dict[str, dict[str, Any]] = {}
            for codex_harness in ("codex-native", "codex"):
                default_model = self._default_model_for_harness(
                    context.owner_id, context.host_id, codex_harness
                )
                mapped_default = codex_route_pool(choice, default_model, "codex", groups)
                if mapped_default is not None:
                    harness_pool: str | None = mapped_default
                elif isinstance(default_model, str) and "/" in default_model:
                    harness_pool = None
                else:
                    harness_pool = default_pool
                if harness_pool is None:
                    harness_quota = (
                        AgentQuota("unknown", None, None, (), reason="storage_unavailable")
                        if not storage_available
                        else missing
                    )
                else:
                    harness_quota = (
                        catalog[harness_pool][0] if harness_pool in catalog else missing
                    )
                harnesses_payload[codex_harness] = {
                    **asdict(harness_quota),
                    "pool": harness_pool,
                    "pools": pools_payload,
                }
            payload["harnesses"] = harnesses_payload
        else:
            default_pool, native_codex_pool = self._codex_official_pool(choice, groups, accounts)
            session_isolated = False
            active_codex_pool: str | None = None
            session_is_routed = False
            if context.product == "codex":
                active_codex_pool = self._resolve_session_codex_pool(
                    context, choice, groups, default_pool
                )
                session_is_routed = any(
                    isinstance(pin, str) and "/" in pin
                    for pin in (
                        context.model_override,
                        context.saved_model,
                        context.model,
                        context.reported_model,
                    )
                )
                session_isolated = (
                    active_codex_pool is None
                    or context.pool is not None
                    or context.saved_pool is not None
                    or active_codex_pool != default_pool
                )
            harness_defaults = {
                codex_harness: self._default_model_for_harness(
                    context.owner_id, context.host_id, codex_harness
                )
                for codex_harness in ("codex-native", "codex")
            }
            any_routed_default = any(
                isinstance(dm, str) and "/" in dm for dm in harness_defaults.values()
            )
            if session_isolated or any_routed_default:
                routed_collides_default = (
                    session_is_routed
                    and active_codex_pool is not None
                    and active_codex_pool == default_pool
                )
                harnesses_payload = {}
                for codex_harness, default_model in harness_defaults.items():
                    if not storage_available:
                        harness_quota = AgentQuota(
                            "unknown", None, None, (), reason="storage_unavailable"
                        )
                    elif isinstance(default_model, str) and "/" in default_model:
                        harness_quota = missing
                    elif routed_collides_default:
                        harness_quota = (
                            raw_native_codex if raw_native_codex is not None else missing
                        )
                    else:
                        harness_quota, _ = self._pool_agent_quota(
                            context.host_id,
                            default_pool,
                            tiers,
                            collab,
                            groups,
                            now,
                            accounts=accounts,
                            raw_native_codex=raw_native_codex,
                            raw_native_codex_ts=raw_native_codex_ts,
                            allow_native_codex=(default_pool == native_codex_pool),
                            context=QuotaContext(
                                context.owner_id,
                                context.host_id,
                                model=default_model,
                                product="codex",
                            ),
                        )
                    harnesses_payload[codex_harness] = asdict(harness_quota)
                payload["harnesses"] = harnesses_payload
        if self.usage_enabled and requester_id == context.owner_id:
            try:
                issues = self.usage_issues(context.owner_id)
                if issues:
                    payload["usage_issues"] = issues
            except Exception:
                _logger.warning("Could not read usage issues", exc_info=True)
        return payload

    @contextmanager
    def usage_board_pool_ids(self, owner: str) -> Iterator[set[str]]:
        """Keep account changes ordered with an arrangement using these pools."""
        with self._account_write_lock:
            self._hydrate(owner, required=True)
            view = self.overview(owner, include_marks=False, record_evidence=False)
            yield {account.id for account in view.accounts}

    def _resolve_owner_account_views(
        self,
        *,
        account_records: list[tuple[str, dict[str, Any]]],
        display_records: list[tuple[str | None, str, dict[str, Any]]],
        tiers: QuotaTiers,
        settings: Any,
        model_groups: Any,
        codex_native_pool: str,
        now: float,
        target_ids: set[str] | None = None,
        host_id: str | None = None,
        allow_native_fallback: bool = True,
        account_scopes: Mapping[str, PoolScope | None] | None = None,
        visible_account_ids: set[str] | None = None,
        archived_member_ids: frozenset[str] | set[str] = frozenset(),
        model: str | None = None,
        candidate_period: str | None = None,
        member_limits_override: Mapping[str, Any] | None = None,
        member_floors: Mapping[str, Any] | None = None,
        work_type_id: str | None = None,
    ) -> tuple[dict[str, UsageAccountView], dict[str, list[str]]]:
        from omnigent.models.model_reference import canonical_pool, canonical_pool_values

        by_id_record = dict(account_records)
        group_decls: dict[str, AccountGroupSection] = {}
        member_of_map: dict[str, list[str]] = defaultdict(list)
        for account_id, record in sorted(account_records):
            decl = _has_active_account_group(record)
            if decl is None:
                continue
            group_decls[account_id] = decl
            for member in decl.members:
                if member.account_id is not None:
                    member_of_map[member.account_id].append(account_id)

        leaf_views: dict[str, UsageAccountView] = {}
        # Multiple accounts can report from one host. Refresh names on the next read.
        host_names: dict[str, str] = {}
        scopes_by_id = account_scopes or {}
        borrowed_hosts: dict[str, str] = {}
        for account_id, record in sorted(account_records):
            if target_ids is not None and account_id not in target_ids:
                continue
            prod = record.get("product")
            scope = scopes_by_id.get(account_id)
            if scope is None:
                scope = resolve_pool_scope(
                    account_id,
                    settings,
                    group_decls.get(account_id),
                    record,
                    model_groups=model_groups,
                )
            _, rec_borrowed_host = _account_visible_for_host(record, host_id, scope)
            if not allow_native_fallback or not isinstance(prod, str):
                native_for_account: list[tuple[str | None, str, dict[str, Any]]] = []
                native_borrowed_host = None
            elif prod == "codex":
                allow_native = canonical_pool(account_id, model_groups) == codex_native_pool
                raw_native = (
                    [item for item in display_records if item[1] == "codex"]
                    if allow_native
                    else []
                )
                native_for_account, native_borrowed_host = _select_scope_display_records(
                    raw_native, host_id=host_id, scope=scope
                )
            else:
                raw_native = [item for item in display_records if item[1] == prod]
                native_for_account, native_borrowed_host = _select_scope_display_records(
                    raw_native, host_id=host_id, scope=scope
                )
            view = self._reported_account(
                account_id,
                record,
                native_for_account,
                tiers,
                settings,
                now,
                account_records,
                host_names=host_names,
            )
            effective_source_host = rec_borrowed_host or native_borrowed_host
            if effective_source_host is not None and view.source_host is None:
                view = view.model_copy(update={"source_host": effective_source_host})
                borrowed_hosts[account_id] = effective_source_host
            elif rec_borrowed_host is not None:
                borrowed_hosts[account_id] = rec_borrowed_host
            elif (
                host_id is not None
                and isinstance(record.get("host_id"), str)
                and record["host_id"]
                and record["host_id"] != host_id
            ):
                borrowed_hosts[account_id] = str(record["host_id"])
            leaf_views[account_id] = view

        limits_map = {
            **settings.session_choice.limits,
            **canonical_pool_values(settings.session_choice.limits, model_groups),
            **(member_limits_override or {}),
        }
        resolved_member_floors = member_floors or {}
        top_resolved: dict[str, UsageAccountView] = {}

        def eval_view(aid: str, visiting: set[str]) -> UsageAccountView | None:
            if aid in top_resolved:
                return top_resolved[aid]
            if aid not in group_decls:
                return leaf_views.get(aid)
            record = by_id_record[aid]
            base_leaf = leaf_views[aid]
            if aid in visiting:
                return base_leaf
            decl = group_decls[aid]
            next_visiting = visiting | {aid}
            group_scope = scopes_by_id.get(aid) or resolve_pool_scope(
                aid, settings, decl, record, model_groups=model_groups
            )
            allow_cross_host_members = group_scope is not None and group_scope.mode == "shared"
            member_views: dict[str, UsageAccountView] = {}
            for member in decl.members:
                if member.account_id is not None:
                    if member.account_id in archived_member_ids:
                        member_views[member.account_id] = UsageAccountView(
                            id=member.account_id,
                            kind="account",
                            display_name=member.account_id,
                            state="disabled",
                            reason="archived",
                            freshness="none",
                        )
                        continue
                    if (
                        not allow_cross_host_members
                        and visible_account_ids is not None
                        and member.account_id not in visible_account_ids
                    ):
                        continue
                    member_view = eval_view(member.account_id, next_visiting)
                    if member_view is not None:
                        member_views[member.account_id] = member_view
            group_sec = (record.get("sections") or {}).get("account_group") or {}
            sec_fresh_until = group_sec.get("fresh_until")
            router_fresh = (
                not group_sec.get("cleared")
                and not _silent_account(record, now)
                and isinstance(sec_fresh_until, (int, float))
                and not isinstance(sec_fresh_until, bool)
                and now <= float(sec_fresh_until)
            )
            raw_report = record.get("report") or {}
            group_read_at = group_sec.get("observed_at") or record.get("read_at")
            combined = account_group_view(
                aid,
                decl,
                member_views,
                router_fresh=router_fresh,
                member_limits=limits_map,
                member_floors=resolved_member_floors,
                now=now,
                tiers=tiers,
                display_name=(raw_report.get("display_name") or aid),
                product=record.get("product"),
                read_at=group_read_at,
                source=group_sec.get("source") or record.get("source"),
                declared_by="router",
                model=model,
                candidate_period=candidate_period,
                work_type_id=work_type_id,
                host_id=host_id,
            )
            if combined.group and router_fresh:
                combined.group._router_fresh_until = float(sec_fresh_until)
            combined.plan = base_leaf.plan
            combined.band = base_leaf.band
            combined.details_url = base_leaf.details_url
            combined.renews_at = base_leaf.renews_at
            combined.balances = base_leaf.balances
            combined.balance_read_at = base_leaf.balance_read_at
            combined.balance_freshness = base_leaf.balance_freshness
            combined.source_type = base_leaf.source_type
            if group_sec.get("source") is not None:
                combined.source = group_sec["source"]
                combined.source_at = group_sec.get("observed_at")
            else:
                combined.source = base_leaf.source
                combined.source_at = base_leaf.source_at
            combined.hosts = base_leaf.hosts
            combined.models = base_leaf.models
            pick_id = combined.group.pick if combined.group is not None else None
            if combined.source_host is None and allow_cross_host_members and host_id is not None:
                if pick_id and pick_id in borrowed_hosts:
                    combined.source_host = borrowed_hosts[pick_id]
                elif pick_id and pick_id in member_views and member_views[pick_id].source_host:
                    combined.source_host = member_views[pick_id].source_host
                elif not (pick_id and pick_id in member_views):
                    for mid, mv in member_views.items():
                        src = mv.source_host or borrowed_hosts.get(mid)
                        if src:
                            combined.source_host = src
                            break
            if combined.source_host is None and base_leaf.source_host is not None:
                combined.source_host = base_leaf.source_host
            obs_list: list[tuple[bool, float | None]] = []
            if base_leaf._pool_observations is not None and (
                base_leaf.windows or base_leaf.balances
            ):
                obs_list.append(base_leaf._pool_observations)
            if any(m.inline_id is not None and m.windows for m in decl.members):
                inline_fresh = router_fresh and any(
                    not w.past_reset and w.remaining_pct is not None and w._is_fresh is not False
                    for w in combined.windows
                )
                obs_list.append((inline_fresh, group_sec.get("observed_at")))
            for mv in member_views.values():
                if mv.state == "disabled":
                    continue
                if mv._pool_observations is not None and (mv.windows or mv.balances):
                    obs_list.append(mv._pool_observations)
                elif mv.windows or mv.balances:
                    obs_list.append((mv.freshness == "fresh", mv.read_at))
            if obs_list:
                combined._pool_observations = (
                    any(flag for flag, _ in obs_list),
                    max((ts for _, ts in obs_list if ts is not None), default=None),
                )
            top_resolved[aid] = combined
            return combined

        all_views: dict[str, UsageAccountView] = {}
        for account_id, _ in sorted(account_records):
            if target_ids is not None and account_id not in target_ids:
                continue
            view = eval_view(account_id, set()) or leaf_views[account_id]
            if account_scopes and account_id in account_scopes:
                view._pool_scope = account_scopes[account_id]
            all_views[account_id] = view
        sorted_members = {aid: sorted(groups) for aid, groups in member_of_map.items()}
        return all_views, sorted_members

    def _normalize_route_target(
        self,
        owner: str,
        route: str,
        *,
        explicit_host_id: str | None = None,
        default_host_id: str | None = None,
    ) -> _RouteTarget:
        from omnigent.harness_plugins import native_agents

        target = _parse_route_target(route)
        if target.product is None:
            return target
        known_products = {"antigravity", "acp", *(agent.key for agent in native_agents())}
        if target.product in known_products:
            return target
        from omnigent.server.routes._sessions.helpers import _resolve_harness_impl
        from omnigent.server.session_choice import choice_quota_product

        cap_host = (
            explicit_host_id
            if explicit_host_id is not None
            else (target.host_id or default_host_id)
        )
        host_caps = self._host_capabilities(owner, cap_host)
        if not target.from_array:
            return replace(
                target,
                product=choice_quota_product(
                    target.product,
                    host_capabilities=host_caps,
                )
                or target.product,
            )
        probe = Conversation(
            id="",
            created_at=0,
            updated_at=0,
            root_conversation_id="",
            agent_id=target.product,
        )
        harness = _resolve_harness_impl(
            probe,
            agent_store=self.agent_store,
            agent_cache=self.agent_cache,
            preserve_acp_namespace=True,
        )
        normalized = choice_quota_product(
            harness or target.product,
            host_capabilities=host_caps,
        )
        return replace(target, product=normalized)

    @staticmethod
    def _matching_route_claim(
        target: _RouteTarget,
        account_records: list[tuple[str, dict[str, Any]]],
        now: float,
        *,
        visible_account_ids: set[str] | None = None,
    ) -> str | None:
        best: tuple[tuple[int, int, int, int, int, float, str], str] | None = None
        for account_id, record in account_records:
            if _record_is_archived(record):
                continue
            if visible_account_ids is not None and account_id not in visible_account_ids:
                continue
            if _silent_account(record, now) and _has_active_account_group(record) is None:
                continue
            raw_route = (record.get("report") or {}).get("route")
            route_sec = (record.get("sections") or {}).get("route") or {}
            if not isinstance(raw_route, dict) or route_sec.get("cleared"):
                continue
            fresh_until = route_sec.get("fresh_until")
            if (
                not isinstance(fresh_until, (int, float))
                or isinstance(fresh_until, bool)
                or now > float(fresh_until)
            ):
                continue
            try:
                claim = RouteClaim.model_validate(raw_route)
            except ValidationError:
                continue
            if not target.product or claim.product != target.product:
                continue
            specificity = 0
            exact_endpoint = 0
            exact_host = 0
            claim_hosts = list(
                dict.fromkeys(([claim.host_id] if claim.host_id else []) + list(claim.host_ids))
            )
            if claim_hosts:
                if target.host_id not in claim_hosts:
                    continue
                specificity += 1
                if len(claim_hosts) == 1:
                    exact_host = 1
            if claim.endpoint is not None:
                if target.endpoint != claim.endpoint:
                    continue
                specificity += 1
                exact_endpoint = 1
            if claim.model_prefixes:
                if target.route_prefix is None or target.route_prefix not in claim.model_prefixes:
                    continue
                specificity += 1
            if claim.launcher and target.is_launcher is False:
                continue
            if claim.models:
                if not target.model:
                    continue
                prefix_lens = [len(pref) for pref in claim.models if target.model.startswith(pref)]
                if not prefix_lens:
                    continue
                bucket_flag = 1
                bucket_len = max(prefix_lens)
            else:
                bucket_flag = 0
                bucket_len = 0
            obs = float(route_sec.get("observed_at") or 0)
            score = (
                exact_endpoint,
                specificity,
                exact_host,
                bucket_flag,
                bucket_len,
                obs,
                account_id,
            )
            if best is None or score > best[0]:
                best = (score, account_id)
        return best[1] if best is not None else None

    @staticmethod
    def _scope_visibility_for_host(
        host_id: str | None,
        raw_accounts: Mapping[str, dict[str, Any]],
        settings: Any,
        group_decls: Mapping[str, AccountGroupSection],
        model_groups: Any,
    ) -> tuple[dict[str, PoolScope | None], set[str] | None]:
        if host_id is None:
            return {}, None
        account_scopes: dict[str, PoolScope | None] = {}
        visible_account_ids: set[str] = set()
        for aid, rec in raw_accounts.items():
            scope = resolve_pool_scope(
                aid,
                settings,
                group_decls.get(aid),
                rec,
                model_groups=model_groups,
            )
            account_scopes[aid] = scope
            if _account_visible_for_host(rec, host_id, scope)[0]:
                visible_account_ids.add(aid)
        return account_scopes, visible_account_ids

    def _resolve_quota_snapshot(
        self,
        owner: str,
        *,
        host_id: str | None,
        now: float,
        refresh_accounts: bool = False,
        collab_settings: Any = None,
        model_groups: Any = None,
        strict_preferences: bool = False,
    ) -> _QuotaResolutionSnapshot:
        from omnigent.server.model_resolution import read_provider_groups

        self._hydrate(owner)
        refreshed_rows: dict[str, dict[str, Any]] | None = None
        if refresh_accounts and self.snapshot_store is not None:
            refreshed_rows = self.snapshot_store.read(owner, prefix="usage.account.")
        preferences_unreadable = False
        if collab_settings is not None and model_groups is not None:
            settings = collab_settings
            resolved_groups = model_groups
        elif strict_preferences:
            try:
                strict_collab, strict_groups = read_authoritative_collab_policy(
                    self.preferences, owner
                )
            except Exception:
                _logger.warning(
                    "Authoritative preferences unavailable for route-hold recovery (%s)",
                    owner,
                    exc_info=True,
                )
                preferences_unreadable = True
                settings = collab_settings if collab_settings is not None else CollabSettings()
                resolved_groups = model_groups if model_groups is not None else {}
            else:
                settings = collab_settings if collab_settings is not None else strict_collab
                resolved_groups = model_groups if model_groups is not None else strict_groups
        else:
            settings = (
                collab_settings
                if collab_settings is not None
                else read_collab_settings(self.preferences, owner)
            )
            resolved_groups = (
                model_groups
                if model_groups is not None
                else read_provider_groups(self.preferences, owner)
            )
        model_groups = resolved_groups
        tiers = QuotaTiers(
            settings.quota_tight_below_pct,
            settings.quota_low_below_pct,
            settings.quota_floor_pct,
        )
        workspace = current_workspace_id()
        with self._lock:
            sampled_at = time.time()
            owner_records: dict[str, dict[str, Any]] = {
                key[2]: deepcopy(record)
                for key, record in self._accounts.items()
                if key[:2] == (workspace, owner)
            }
            if refreshed_rows is not None:
                for storage_key, db_record in refreshed_rows.items():
                    if db_record.get("schema_version") != 1:
                        continue
                    aid = db_record.get("account_id") or storage_key.removeprefix("usage.account.")
                    merged = _merge_account_records(owner_records.get(aid), db_record)
                    if merged is not None:
                        owner_records[aid] = merged
            archived_ids = frozenset(
                aid for aid, record in owner_records.items() if _record_is_archived(record)
            )
            raw_accounts = {
                aid: record for aid, record in owner_records.items() if aid not in archived_ids
            }
            group_decls: dict[str, AccountGroupSection] = {}
            for aid, rec in raw_accounts.items():
                decl = _has_active_account_group(rec)
                if decl is not None:
                    group_decls[aid] = decl
            raw_account_items = list(raw_accounts.items())
            _, codex_native_pool = self._codex_official_pool(
                settings.session_choice, model_groups, raw_account_items
            )
            display_records = [
                (key[2], key[3], deepcopy(record))
                for key, record in self._display.items()
                if key[:2] == (workspace, owner)
            ]
        account_scopes, visible_account_ids = self._scope_visibility_for_host(
            host_id,
            raw_accounts,
            settings,
            group_decls,
            model_groups,
        )
        return _QuotaResolutionSnapshot(
            owner=owner,
            now=now,
            sampled_at=sampled_at,
            settings=settings,
            model_groups=model_groups,
            tiers=tiers,
            raw_accounts=raw_accounts,
            raw_account_items=raw_account_items,
            archived_ids=archived_ids,
            group_decls=group_decls,
            codex_native_pool=codex_native_pool,
            display_records=display_records,
            host_id=host_id,
            account_scopes=account_scopes,
            visible_account_ids=visible_account_ids,
            preferences_unreadable=preferences_unreadable,
        )

    @staticmethod
    def _router_claim_clear_evidence(
        *,
        hold: Any,
        claimed_id: str | None,
        chosen_view: UsageAccountView | None,
        matched_claim: bool,
        claim_source: Literal["router", "user", "import", "account", "native"] | None,
        raw_accounts: Mapping[str, dict[str, Any]],
        group_decls: Mapping[str, AccountGroupSection],
        all_views: Mapping[str, UsageAccountView],
        target: _RouteTarget,
        route: str,
        pool: str,
        raw_pool: str | None,
        model: str | None,
        settings: Any,
        model_groups: Any,
        candidate_period: str | None,
        member_limits: Mapping[str, Any] | None,
        member_floors: Mapping[str, Any] | None,
        work_type_id: str | None,
        user_named: bool,
        require_exact_endpoint_for_clear: bool,
        link: Any,
        now: float,
    ) -> tuple[float, float] | None:
        """Return the oldest observation and earliest expiry on the selected route."""
        if (
            not matched_claim
            or claim_source != "router"
            or hold.state != "limited"
            or hold.code != "relay_limit"
            or claimed_id is None
            or claimed_id not in raw_accounts
            or chosen_view is None
        ):
            return None
        claimed_rec = raw_accounts[claimed_id]
        if require_exact_endpoint_for_clear or target.endpoint is not None:
            raw_route = (claimed_rec.get("report") or {}).get("route")
            try:
                claim = (
                    RouteClaim.model_validate(raw_route) if isinstance(raw_route, dict) else None
                )
            except ValidationError:
                claim = None
            if claim is None or claim.endpoint is None or claim.endpoint != target.endpoint:
                return None
        claimed_route_sec = (claimed_rec.get("sections") or {}).get("route") or {}
        if claimed_route_sec.get("cleared"):
            return None
        route_fresh_until = claimed_route_sec.get("fresh_until")
        if (
            not isinstance(route_fresh_until, (int, float))
            or isinstance(route_fresh_until, bool)
            or now > float(route_fresh_until)
        ):
            return None
        claimed_route_obs = _section_evidence_at(
            claimed_route_sec, float(claimed_route_sec.get("observed_at") or 0.0)
        )
        claimed_unavail_at = float(claimed_rec.get("last_unavailable_at") or 0.0)
        if (claimed_rec.get("report") or {}).get("status", "available") != "available":
            return None
        if (
            claimed_route_obs is None
            or claimed_route_obs <= hold.observed_at
            or claimed_route_obs <= claimed_unavail_at
        ):
            return None

        valid_until = float(route_fresh_until)
        min_obs = claimed_route_obs
        cur_gid = claimed_id
        visited: set[str] = set()
        for _ in range(8):
            if cur_gid in visited or cur_gid not in raw_accounts:
                return None
            visited.add(cur_gid)
            cur_rec = raw_accounts[cur_gid]
            if _record_is_archived(cur_rec) or _silent_account(cur_rec, now):
                return None
            if (cur_rec.get("report") or {}).get("status", "available") != "available":
                return None
            cur_group_sec = (cur_rec.get("sections") or {}).get("account_group") or {}
            if cur_group_sec.get("cleared"):
                return None
            group_fresh_until = cur_group_sec.get("fresh_until")
            if (
                not isinstance(group_fresh_until, (int, float))
                or isinstance(group_fresh_until, bool)
                or now > float(group_fresh_until)
            ):
                return None
            cur_group_obs = _section_evidence_at(
                cur_group_sec, float(cur_group_sec.get("observed_at") or 0.0)
            )
            cur_group_unavail = float(cur_rec.get("last_unavailable_at") or 0.0)
            if (
                cur_group_obs is None
                or cur_group_obs <= hold.observed_at
                or cur_group_obs <= cur_group_unavail
            ):
                return None
            valid_until = min(valid_until, float(group_fresh_until))
            min_obs = min(min_obs, cur_group_obs)
            cur_view = all_views.get(cur_gid)
            decl = group_decls.get(cur_gid)
            if (
                cur_view is None
                or decl is None
                or cur_view.state in {"exhausted", "stopped", "disabled", "unknown"}
                or cur_view.group is None
                or cur_view.group.usable <= 0
                or cur_view.group.pick is None
                or cur_view.group.pick_source != "router"
                or cur_view.group.pick_disagrees
            ):
                return None
            declared_pick = (
                decl.host_picks.get(target.host_id) if target.host_id else None
            ) or decl.pick
            if declared_pick != cur_view.group.pick:
                return None
            if not any(
                member.id == cur_view.group.pick and member.status == "available"
                for member in cur_view.group.members
            ):
                return None
            member_decl = next(
                (member for member in decl.members if member.member_id == cur_view.group.pick),
                None,
            )
            if member_decl is None or member_decl.available is False:
                return None
            if member_decl.account_id is not None:
                if member_decl.account_id in group_decls:
                    cur_gid = member_decl.account_id
                    continue
                leaf_id = member_decl.account_id
                leaf_view = all_views.get(leaf_id)
                leaf_rec = raw_accounts.get(leaf_id)
                if (
                    leaf_view is None
                    or leaf_rec is None
                    or leaf_view.freshness != "fresh"
                    or leaf_view.state in {"exhausted", "stopped", "disabled", "unknown"}
                    or (leaf_rec.get("report") or {}).get("status", "available") != "available"
                ):
                    return None
                leaf_unavail = float(leaf_rec.get("last_unavailable_at") or 0.0)
                leaf_windows_sec = (leaf_rec.get("sections") or {}).get("windows") or {}
                leaf_read_at = float(
                    leaf_view.read_at
                    if leaf_view.read_at is not None
                    else (leaf_rec.get("read_at") or 0.0)
                )
                leaf_recv = _finite_number(
                    leaf_windows_sec.get("first_received_at")
                    if "first_received_at" in leaf_windows_sec
                    else leaf_rec.get("first_received_at")
                )
                if leaf_recv is None:
                    return None
                leaf_evidence = min(leaf_read_at, leaf_recv)
                if leaf_evidence <= leaf_unavail or leaf_evidence <= hold.observed_at:
                    return None
                min_obs = min(min_obs, leaf_evidence)
                leaf_expiry = _finite_number(leaf_windows_sec.get("fresh_until"))
                if leaf_expiry is None:
                    leaf_expiry = _finite_number(leaf_rec.get("fresh_until"))
                # accept_snapshot caps a reading at one hour even without a reported expiry.
                valid_until = min(valid_until, leaf_read_at + 3600)
                if leaf_expiry is not None:
                    valid_until = min(valid_until, leaf_expiry)
            break
        else:
            return None

        from omnigent.server.session_choice import (
            SessionChoice,
            candidate_period_for,
            route_hold_clear_blocked_by_policy,
        )

        choice_cfg = getattr(settings, "session_choice", None)
        if not isinstance(choice_cfg, SessionChoice):
            choice_cfg = SessionChoice()
        route_agent: str | None = None
        try:
            parsed_route = json.loads(route)
        except (ValueError, TypeError):
            parsed_route = None
        if (
            isinstance(parsed_route, list)
            and len(parsed_route) >= 3
            and isinstance(parsed_route[1], str)
        ):
            route_agent = parsed_route[1]
        effective_period = candidate_period
        if effective_period is None and route_agent:
            period_rules: dict[tuple[str, str | None], str] = {}
            for rule in getattr(settings, "quota_period_rules", ()) or ():
                period_rules.setdefault((rule["agent"], rule.get("model")), rule["period"])
            if period_rules:
                effective_period = candidate_period_for(
                    period_rules, model_groups, route_agent, model
                )
        if route_hold_clear_blocked_by_policy(
            choice_cfg,
            chosen_view,
            now,
            pool=pool,
            raw_pool=raw_pool,
            host=target.host_id,
            agent_id=route_agent,
            product=target.product,
            model=model,
            groups=model_groups,
            floor_off=member_floors,
            member_limits=member_limits,
            work_type_id=work_type_id,
            candidate_period=effective_period,
            user_named=user_named,
            link=link,
        ):
            return None
        return (min_obs, valid_until) if now <= valid_until else None

    def _resolve_from_snapshot(
        self,
        snapshot: _QuotaResolutionSnapshot,
        *,
        pool: str,
        raw_pool: str | None = None,
        route: str | None,
        host_id: str | None = None,
        product: str | None = None,
        endpoint: str | None = None,
        infer_endpoint: bool = True,
        require_exact_endpoint_for_clear: bool = False,
        is_launcher: bool | None = None,
        is_official: bool | None = None,
        model: str | None = None,
        candidate_period: str | None = None,
        member_limits: Mapping[str, Any] | None = None,
        member_floors: Mapping[str, Any] | None = None,
        work_type_id: str | None = None,
        user_named: bool = False,
        route_holds: Any = None,
        mutate_route_holds: bool = True,
        link: Any = None,
    ) -> QuotaResolution:
        from omnigent.models.model_reference import canonical_pool
        from omnigent.usage.route_holds import RouteHold

        owner = snapshot.owner
        now = snapshot.now
        settings = snapshot.settings
        model_groups = snapshot.model_groups
        tiers = snapshot.tiers
        raw_accounts = snapshot.raw_accounts
        group_decls = snapshot.group_decls
        codex_native_pool = snapshot.codex_native_pool
        display_records = snapshot.display_records

        target = (
            self._normalize_route_target(
                owner,
                route,
                explicit_host_id=host_id,
                default_host_id=snapshot.host_id,
            )
            if route is not None
            else _RouteTarget()
        )
        if model is not None:
            m_prefix, m_sep, m_name = model.partition("/")
            effective_model = m_name if (m_sep and m_name) else model
            effective_prefix = m_prefix if m_sep else target.route_prefix
        else:
            effective_model = target.model
            effective_prefix = target.route_prefix
        effective_host = host_id if host_id is not None else (target.host_id or snapshot.host_id)
        resolved_product = target.product
        if product is not None:
            from omnigent.harness_plugins import native_agents

            known_products = {"antigravity", "acp", *(agent.key for agent in native_agents())}
            if product in known_products:
                resolved_product = product
            else:
                from omnigent.server.session_choice import choice_quota_product

                resolved_product = (
                    choice_quota_product(
                        product,
                        host_capabilities=self._host_capabilities(owner, effective_host),
                    )
                    or product
                )
        target = replace(
            target,
            host_id=effective_host,
            product=resolved_product,
            endpoint=target.endpoint if infer_endpoint and endpoint is None else endpoint,
            is_launcher=is_launcher if is_launcher is not None else target.is_launcher,
            model=effective_model,
            route_prefix=effective_prefix,
        )
        canon_pool = canonical_pool(pool, model_groups)
        if target.host_id == snapshot.host_id:
            account_scopes = snapshot.account_scopes
            visible_account_ids = snapshot.visible_account_ids
        else:
            account_scopes, visible_account_ids = self._scope_visibility_for_host(
                target.host_id,
                raw_accounts,
                settings,
                group_decls,
                model_groups,
            )

        can_match_claim = route is not None or any(
            val is not None
            for val in (target.product, target.endpoint, target.is_launcher, target.model)
        )
        claimed_id = (
            self._matching_route_claim(
                target,
                snapshot.raw_account_items,
                now,
                visible_account_ids=visible_account_ids,
            )
            if can_match_claim
            else None
        )
        seed_ids = (
            {claimed_id}
            if claimed_id is not None and claimed_id in raw_accounts
            else {
                aid
                for aid in raw_accounts
                if aid == pool
                or canonical_pool(aid, model_groups) == canon_pool
                or (
                    group_decls.get(aid) is not None
                    and group_decls[aid].bucket == pool
                    and (
                        target.product is None
                        or raw_accounts[aid].get("product") == target.product
                    )
                )
            }
        )
        needed_ids: set[str] = set()
        stack = list(seed_ids)
        while stack:
            aid = stack.pop()
            if aid in needed_ids or aid not in raw_accounts:
                continue
            needed_ids.add(aid)
            decl = group_decls.get(aid)
            if decl is not None:
                stack.extend(m.account_id for m in decl.members if m.account_id is not None)
            parent_ref = _record_parent_account_id(raw_accounts[aid])
            if parent_ref is not None:
                stack.append(parent_ref)
        if needed_ids:
            for aid, rec in raw_accounts.items():
                if aid in needed_ids:
                    continue
                if _record_parent_account_id(rec) in needed_ids:
                    needed_ids.add(aid)
        projection_ids = set(needed_ids)
        krill_reads = {
            raw_accounts[aid].get("read_at")
            for aid in needed_ids
            if raw_accounts[aid].get("source") == "krill"
        }
        if krill_reads:
            for aid, rec in raw_accounts.items():
                if (
                    aid not in projection_ids
                    and rec.get("source") == "krill"
                    and rec.get("read_at") in krill_reads
                    and _GATEWAY_CARD_ID.fullmatch(aid)
                ):
                    projection_ids.add(aid)
        projection_records = [(aid, deepcopy(raw_accounts[aid])) for aid in sorted(projection_ids)]
        member_of_override: dict[str, list[str]] = defaultdict(list)
        for gid, decl in sorted(group_decls.items()):
            for m in decl.members:
                if m.account_id is not None and m.account_id in needed_ids:
                    member_of_override[m.account_id].append(gid)
        allow_native = is_official if is_official is not None else _route_allows_native(target)
        all_views, _ = self._resolve_owner_account_views(
            account_records=projection_records,
            display_records=display_records,
            tiers=tiers,
            settings=settings,
            model_groups=model_groups,
            codex_native_pool=codex_native_pool,
            now=now,
            target_ids=needed_ids,
            host_id=target.host_id,
            allow_native_fallback=allow_native,
            account_scopes=account_scopes,
            visible_account_ids=visible_account_ids,
            archived_member_ids=snapshot.archived_ids,
            model=target.model,
            candidate_period=candidate_period,
            member_limits_override=member_limits,
            member_floors=member_floors,
            work_type_id=work_type_id,
        )
        for aid, view in all_views.items():
            view.member_of = list(member_of_override.get(aid, ()))

        def _hold_state_for(
            chosen_view: UsageAccountView | None,
            *,
            matched_claim: bool,
            claim_source: Literal["router", "user", "import", "account", "native"] | None,
        ) -> tuple[Literal["active", "cleared", "none"], tuple[float, float] | None, bool, bool]:
            if route is None or route_holds is None:
                return "none", None, False, False
            hold = route_holds.get(owner, route)
            if hold is None:
                return "none", None, False, False
            if not hold.blocks(now):
                if hold.last_success_at is not None and hold.last_success_at > hold.observed_at:
                    return "cleared", None, False, False
                return "none", None, False, False
            if snapshot.preferences_unreadable:
                return "active", None, False, False
            evidence = self._router_claim_clear_evidence(
                hold=hold,
                claimed_id=claimed_id,
                chosen_view=chosen_view,
                matched_claim=matched_claim,
                claim_source=claim_source,
                raw_accounts=raw_accounts,
                group_decls=group_decls,
                all_views=all_views,
                target=target,
                route=route,
                pool=pool,
                raw_pool=raw_pool,
                model=model,
                settings=settings,
                model_groups=model_groups,
                candidate_period=candidate_period,
                member_limits=member_limits,
                member_floors=member_floors,
                work_type_id=work_type_id,
                user_named=user_named,
                require_exact_endpoint_for_clear=require_exact_endpoint_for_clear,
                link=link,
                now=now,
            )
            if evidence is None:
                return "active", None, False, False
            evidence_at, _ = evidence
            endpoint_wide = False
            model_scoped = True
            claimed_rec = raw_accounts.get(claimed_id) if claimed_id is not None else None
            raw_route = (
                (claimed_rec.get("report") or {}).get("route")
                if isinstance(claimed_rec, dict)
                else None
            )
            if isinstance(raw_route, dict):
                try:
                    claim = RouteClaim.model_validate(raw_route)
                except ValidationError:
                    claim = None
                if claim is not None:
                    model_scoped = bool(claim.models)
                    endpoint_wide = bool(not claim.model_prefixes and not claim.models)
            if not mutate_route_holds:
                return "active", evidence, endpoint_wide, model_scoped
            if route_holds.record(
                owner,
                RouteHold(
                    route=route,
                    state=None,
                    observed_at=evidence_at,
                    last_success_at=evidence_at,
                ),
                store=self.snapshot_store,
                require_state="limited",
                require_code="relay_limit",
            ):
                return "cleared", evidence, endpoint_wide, model_scoped
            return "active", None, False, False

        def _make_resolution(
            view: UsageAccountView | None,
            *,
            matched_claim: bool,
            claim_source: Literal["router", "user", "import", "account", "native"] | None,
        ) -> QuotaResolution:
            hold_state, evidence, endpoint_wide, model_scoped = _hold_state_for(
                view, matched_claim=matched_claim, claim_source=claim_source
            )
            res = QuotaResolution(
                view=view,
                matched_claim=matched_claim,
                claim_source=claim_source,
                hold_state=hold_state,
            )
            if evidence is not None:
                object.__setattr__(res, "_clear_evidence_at", evidence[0])
                object.__setattr__(res, "_clear_valid_until", evidence[1])
                if endpoint_wide:
                    object.__setattr__(res, "_clear_endpoint_wide", True)
                if model_scoped:
                    object.__setattr__(res, "_clear_model_scoped", True)
            return res

        if claimed_id is not None and claimed_id in all_views:
            claimed_view = all_views[claimed_id]
            return _make_resolution(
                claimed_view.model_copy(
                    update={
                        "route": RouteView(
                            label=claimed_view.display_name,
                            source="router",
                            state=_route_state_for_view(claimed_view),
                        )
                    }
                ),
                matched_claim=True,
                claim_source="router",
            )

        records_by_id = dict(projection_records)
        group_priority = {"router": 4, "user": 3, "import": 2}
        candidates: list[tuple[tuple[int, int, int, int, float, str], UsageAccountView]] = []
        for aid, view in all_views.items():
            decl = group_decls.get(aid)
            bucket_match = (
                decl is not None
                and decl.bucket == pool
                and (target.product is None or records_by_id[aid].get("product") == target.product)
            )
            if (
                aid != pool
                and canonical_pool(aid, model_groups) != canon_pool
                and not bucket_match
            ):
                continue
            if visible_account_ids is not None and aid not in visible_account_ids:
                continue
            rec = records_by_id[aid]
            if _record_is_archived(rec):
                continue
            src_prio = (
                group_priority.get(view.group.declared_by, 1) if view.group is not None else 1
            )
            candidates.append(
                (
                    (
                        0 if view.state == "disabled" else 1,
                        src_prio,
                        1 if aid == pool else 0,
                        1
                        if target.host_id is not None and rec.get("host_id") == target.host_id
                        else 0,
                        _account_sort_ts(rec),
                        aid,
                    ),
                    view,
                )
            )
        if candidates:
            _, chosen = max(candidates, key=lambda item: item[0])
            source_kind: Literal["router", "user", "import", "account", "native"] = (
                chosen.group.declared_by
                if chosen.group is not None
                else ("native" if chosen.kind == "native" else "account")
            )
            if route is not None and chosen.route is None:
                route_src: Literal["router", "account"] = (
                    "router" if source_kind == "router" and chosen.group else "account"
                )
                chosen = chosen.model_copy(
                    update={
                        "route": RouteView(
                            label=chosen.display_name,
                            source=route_src,
                            state=_route_state_for_view(chosen),
                        )
                    }
                )
            return _make_resolution(chosen, matched_claim=False, claim_source=source_kind)

        native_product = (
            "codex"
            if pool == codex_native_pool
            else pool
            if pool in {"claude", "codex", *(p for _, p, _ in display_records)}
            else None
        )
        ag_bucket: str | None = None
        if native_product is None and (
            target.product == "antigravity"
            or pool in {"gemini", "claude-gpt"}
            or pool.startswith("native:antigravity:")
        ):
            if pool.startswith("native:antigravity:"):
                ag_bucket = pool.split(":")[-1]
            elif (effective_model and effective_model.startswith("gemini-")) or pool == "gemini":
                ag_bucket = "gemini"
            else:
                ag_bucket = "claude-gpt"
            candidate_ag = f"antigravity:{ag_bucket}"
            if any(p == candidate_ag for _, p, _ in display_records):
                native_product = candidate_ag
        if native_product is not None and allow_native:
            native_scope = resolve_pool_scope(
                pool, settings, None, None, model_groups=model_groups
            )
            matching_native, native_source_host = _select_scope_display_records(
                [item for item in display_records if item[1] == native_product],
                host_id=target.host_id,
                scope=native_scope,
            )
            if matching_native:
                native_id = (
                    codex_native_pool
                    if native_product == "codex" and codex_native_pool.startswith("native:")
                    else (
                        f"native:antigravity:{target.host_id}:{ag_bucket}"
                        if ag_bucket is not None and target.host_id is not None
                        else None
                    )
                )
                native_view = self._native_account(
                    "antigravity" if ag_bucket is not None else native_product,
                    matching_native,
                    tiers,
                    settings,
                    now,
                    account_id=native_id,
                    source_host=native_source_host,
                )
                if route is not None and native_view.route is None:
                    native_view = native_view.model_copy(
                        update={
                            "route": RouteView(
                                label=native_view.display_name,
                                source="account",
                                state=_route_state_for_view(native_view),
                            )
                        }
                    )
                return _make_resolution(native_view, matched_claim=False, claim_source="native")
        return _make_resolution(None, matched_claim=False, claim_source=None)

    def resolve_quotas_batch(
        self,
        owner: str,
        queries: Sequence[Mapping[str, Any]],
        now: float,
        *,
        host_id: str | None = None,
        member_limits: Mapping[str, Any] | None = None,
        member_floors: Mapping[str, Any] | None = None,
        work_type_id: str | None = None,
        user_named: bool = False,
        route_holds: Any = None,
        mutate_route_holds: bool = True,
        collab_settings: Any = None,
        model_groups: Any = None,
    ) -> list[QuotaResolution]:
        """Resolve multiple pool/route quota queries using one owner-scoped snapshot."""
        if not queries:
            return []
        refresh_accounts = route_holds is not None or any(
            q.get("route_holds") is not None for q in queries
        )
        snapshot = self._resolve_quota_snapshot(
            owner,
            host_id=host_id,
            now=now,
            refresh_accounts=refresh_accounts,
            collab_settings=collab_settings,
            model_groups=model_groups,
            strict_preferences=refresh_accounts,
        )
        return [
            self._resolve_from_snapshot(
                snapshot,
                pool=q["pool"],
                raw_pool=q.get("raw_pool"),
                route=q.get("route"),
                host_id=q.get("host_id"),
                product=q.get("product"),
                endpoint=q.get("endpoint"),
                # Explicit unknown from the selector must survive parsing the hold key.
                infer_endpoint="endpoint" not in q,
                require_exact_endpoint_for_clear=bool(
                    q.get("require_exact_endpoint_for_clear", False)
                ),
                is_launcher=q.get("is_launcher"),
                is_official=q.get("is_official"),
                model=q.get("model"),
                candidate_period=q.get("candidate_period"),
                member_limits=q.get("member_limits", member_limits),
                member_floors=q.get("member_floors", member_floors),
                work_type_id=q.get("work_type_id", work_type_id),
                user_named=bool(q.get("user_named", user_named)),
                route_holds=q.get("route_holds", route_holds),
                mutate_route_holds=bool(q.get("mutate_route_holds", mutate_route_holds)),
                link=q.get("link"),
            )
            for q in queries
        ]

    def resolve_quota(
        self,
        owner: str,
        pool: str,
        route: str | None,
        now: float,
        *,
        host_id: str | None = None,
        product: str | None = None,
        endpoint: str | None = None,
        infer_endpoint: bool = True,
        require_exact_endpoint_for_clear: bool = False,
        is_launcher: bool | None = None,
        is_official: bool | None = None,
        model: str | None = None,
        candidate_period: str | None = None,
        member_limits: Mapping[str, Any] | None = None,
        member_floors: Mapping[str, Any] | None = None,
        raw_pool: str | None = None,
        work_type_id: str | None = None,
        user_named: bool = False,
        route_holds: Any = None,
        mutate_route_holds: bool = True,
        link: Any = None,
        collab_settings: Any = None,
        model_groups: Any = None,
    ) -> QuotaResolution:
        """Resolve one pool/route quota view via route claims, groups, or native fallback."""
        snapshot = self._resolve_quota_snapshot(
            owner,
            host_id=host_id,
            now=now,
            refresh_accounts=route_holds is not None,
            collab_settings=collab_settings,
            model_groups=model_groups,
            strict_preferences=route_holds is not None,
        )
        return self._resolve_from_snapshot(
            snapshot,
            pool=pool,
            raw_pool=raw_pool,
            route=route,
            host_id=host_id,
            product=product,
            endpoint=endpoint,
            infer_endpoint=infer_endpoint,
            require_exact_endpoint_for_clear=require_exact_endpoint_for_clear,
            is_launcher=is_launcher,
            is_official=is_official,
            model=model,
            candidate_period=candidate_period,
            member_limits=member_limits,
            member_floors=member_floors,
            work_type_id=work_type_id,
            user_named=user_named,
            route_holds=route_holds,
            mutate_route_holds=mutate_route_holds,
            link=link,
        )

    def resolve_quota_view(
        self,
        owner: str,
        pool: str,
        route: str | None,
        now: float,
        *,
        host_id: str | None = None,
        product: str | None = None,
        endpoint: str | None = None,
        is_launcher: bool | None = None,
        is_official: bool | None = None,
        model: str | None = None,
    ) -> UsageAccountView | None:
        """Resolve one pool/route quota view via route claims then pool fallback."""
        return self.resolve_quota(
            owner,
            pool,
            route,
            now,
            host_id=host_id,
            product=product,
            endpoint=endpoint,
            is_launcher=is_launcher,
            is_official=is_official,
            model=model,
        ).view

    def overview(
        self,
        owner: str,
        *,
        now: float | None = None,
        include_marks: bool = True,
        record_evidence: bool = True,
        host_id: str | None = None,
        settings: Any = None,
        include_archived: bool = False,
    ) -> UsageOverview:
        return self._build_overview_accounts(
            owner,
            now=now,
            include_marks=include_marks,
            record_evidence=record_evidence,
            host_id=host_id,
            settings=settings,
            include_archived=include_archived,
        )

    def _build_overview_accounts(
        self,
        owner: str,
        *,
        now: float | None = None,
        include_marks: bool = True,
        record_evidence: bool = True,
        host_id: str | None = None,
        settings: Any = None,
        include_archived: bool = False,
    ) -> UsageOverview:
        now = time.time() if now is None else now
        explicit_settings = settings is not None
        tiers, quotas, _, resolved_settings, model_groups, _, _, _ = self._evaluate_scoped(
            QuotaContext(owner, host_id), now=now, all_hosts=host_id is None
        )
        if settings is None:
            settings = resolved_settings
        workspace = current_workspace_id()
        with self._lock:
            all_owner_records = [
                (key[2], deepcopy(record))
                for key, record in self._accounts.items()
                if key[:2] == (workspace, owner)
            ]
            display_records = [
                (key[2], key[3], deepcopy(record))
                for key, record in self._display.items()
                if key[:2] == (workspace, owner)
            ]
        has_merged_claude = any(
            aid != "claude"
            and rec.get("product") == "claude"
            and not _record_is_archived(rec)
            and not _record_is_windowless_attachment(rec)
            for aid, rec in all_owner_records
        )
        account_records = [
            (aid, record)
            for aid, record in all_owner_records
            if not _record_is_windowless_attachment(record)
            and (include_archived or not _record_is_archived(record))
            and (
                include_archived
                or not has_merged_claude
                or aid != "claude"
                or _has_active_account_group(record) is not None
                or bool((record.get("report") or {}).get("route"))
            )
        ]
        from omnigent.models.model_reference import canonical_pool

        _, codex_native_pool = self._codex_official_pool(
            settings.session_choice, model_groups, account_records
        )
        all_owner_map = dict(all_owner_records)
        account_scopes: dict[str, PoolScope | None] = {}
        visible_account_ids: set[str] | None = None
        if host_id is not None:
            visible_account_ids = set()
            for aid, rec in account_records:
                decl = _has_active_account_group(rec)
                scope = resolve_pool_scope(aid, settings, decl, rec, model_groups=model_groups)
                account_scopes[aid] = scope
                if _account_visible_for_host(rec, host_id, scope)[0]:
                    visible_account_ids.add(aid)
        linked: set[str] = set()
        for account_id, record in account_records:
            if visible_account_ids is not None and account_id not in visible_account_ids:
                continue
            prod = record.get("product")
            if not isinstance(prod, str):
                continue
            if prod == "codex":
                if canonical_pool(account_id, model_groups) == codex_native_pool:
                    linked.add("codex")
            else:
                linked.add(prod)
        accounts: list[UsageAccountView] = []
        native_products = {"claude", "codex"}
        for rec_host_id, product, record in display_records:
            if product.startswith("antigravity:"):
                bucket = product.removeprefix("antigravity:")
                ag_id = f"native:antigravity:{rec_host_id}:{bucket}"
                ag_scope = resolve_pool_scope(
                    ag_id, settings, None, None, model_groups=model_groups
                ) or resolve_pool_scope(bucket, settings, None, None, model_groups=model_groups)
                if host_id is not None:
                    if ag_scope is not None and ag_scope.mode == "exclusive":
                        if host_id != ag_scope.host_id or rec_host_id != ag_scope.host_id:
                            continue
                    elif ag_scope is None and rec_host_id != host_id:
                        continue
                accounts.append(
                    self._native_account(
                        "antigravity",
                        [(rec_host_id, product, record)],
                        tiers,
                        settings,
                        now,
                        account_id=ag_id,
                        source_host=(
                            rec_host_id if rec_host_id and rec_host_id != host_id else None
                        ),
                    )
                )
            else:
                native_products.add(product)
        # A quota attachment does not identify unmetered usage. Keep its
        # remainder selectable without repeating the attached quota reading.
        # Historical hours still see archived links, even when their tiles are hidden.
        ambiguous = ambiguous_native_targets(all_owner_map)
        for product in sorted(native_products):
            if product in linked and product not in ambiguous:
                continue
            raw_records = [item for item in display_records if item[1] == product]
            if product in linked:
                raw_records = []
            native_id = (
                codex_native_pool
                if product == "codex" and codex_native_pool.startswith("native:")
                else ambiguous.get(product)
            )
            native_scope = resolve_pool_scope(
                native_id or product, settings, None, None, model_groups=model_groups
            )
            if (
                host_id is not None
                and native_scope is not None
                and native_scope.mode == "exclusive"
            ):
                if host_id != native_scope.host_id:
                    continue
            scoped_records, borrowed_native_host = _select_scope_display_records(
                raw_records, host_id=host_id, scope=native_scope
            )
            accounts.append(
                self._native_account(
                    product,
                    scoped_records,
                    tiers,
                    settings,
                    now,
                    account_id=native_id,
                    source_host=borrowed_native_host,
                )
            )
        target_eval_ids: set[str] | None = None
        if visible_account_ids is not None:
            target_eval_ids = set(visible_account_ids)
            for aid in list(visible_account_ids):
                rec = all_owner_map.get(aid)
                if rec is None:
                    continue
                decl = _has_active_account_group(rec)
                if decl is not None:
                    scope = account_scopes.get(aid)
                    if scope is not None and scope.mode == "shared":
                        for m in decl.members:
                            if m.account_id is not None and m.account_id in all_owner_map:
                                target_eval_ids.add(m.account_id)
        archived_member_ids = (
            frozenset(aid for aid, rec in all_owner_records if _record_is_archived(rec))
            if not include_archived
            else frozenset()
        )
        all_views_by_id, member_of_map = self._resolve_owner_account_views(
            account_records=all_owner_records,
            display_records=display_records,
            tiers=tiers,
            settings=settings,
            model_groups=model_groups,
            codex_native_pool=codex_native_pool,
            archived_member_ids=archived_member_ids,
            now=now,
            target_ids=target_eval_ids,
            host_id=host_id,
            account_scopes=account_scopes,
            visible_account_ids=visible_account_ids,
        )
        for account_id, record in sorted(account_records):
            if visible_account_ids is not None and account_id not in visible_account_ids:
                continue
            view = all_views_by_id[account_id]
            view.compact_label = record.get("compact_label")
            accounts.append(view)
        # Suppress ambiguous titles only in this overview, keeping the stored
        # labels available if a conflicting account is renamed or removed.
        names = Counter(
            label
            for account in accounts
            for label in {
                account.display_name.strip().casefold(),
                (account.compact_label or "").casefold(),
            }
            if label
        )
        for account in accounts:
            if account.compact_label and names[account.compact_label.casefold()] > 1:
                account.compact_label = None
            account.member_of = list(member_of_map.get(account.id, ()))
        from omnigent.harness_plugins import native_agents

        missing = AgentQuota("unknown", None, None, (), reason="no_report")
        if record_evidence and self.event_store is not None:
            # Tier history is a side record; a failure there must not fail the read.
            try:
                self.event_store.record_quota_tiers(owner, accounts, tiers, now)
            except Exception:
                _logger.exception("Recording quota tier changes failed for owner %s", owner)
        result = UsageOverview(
            generated_at=now,
            tiers=asdict(tiers),
            accounts=accounts,
            agents={
                agent.key: asdict(quotas.get(agent.key, missing)) for agent in native_agents()
            },
        )
        if include_marks and self.usage_enabled and self.hours_store is not None:
            # The marks fold reads the display view; reuse this one when it is that view.
            try:

                def compute_marks() -> dict[str, Any]:
                    projected = self.activity(
                        owner,
                        range_key="h24",
                        now=now,
                        record_evidence=record_evidence,
                        overview=result,
                    )
                    return {item["account"]: item["error_mark"] for item in projected["accounts"]}

                if record_evidence or explicit_settings:
                    marks = compute_marks()
                else:
                    marks = self.read_cache.get_or_compute(
                        (
                            "marks_h24",
                            workspace,
                            owner,
                            host_id,
                            bool(include_archived),
                        ),
                        version_token=(self.read_cache.version(owner), int(now // 300)),
                        ttl_s=360.0,
                        compute=compute_marks,
                    )
                for account in accounts:
                    account.mark = marks.get(account.id)
            except Exception:
                _logger.warning("Could not read usage error marks", exc_info=True)
        return result

    def _activity_meters(self, owner: str) -> dict[tuple[str, str], set[str | None]]:
        from omnigent.runtime.instruction_layers import quota_product_for_harness
        from omnigent.server.routes._sessions.helpers import (
            _resolve_harness_impl,
            _resolve_llm_model,
        )
        from omnigent.server.session_choice import ordered_links

        settings = read_collab_settings(self.preferences, owner).session_choice
        meters: dict[tuple[str, str], set[str | None]] = defaultdict(set)
        products: dict[str, str | None] = {}
        default_models: dict[str, str | None] = {}
        for link in ordered_links(settings):
            probe = Conversation(
                id="", created_at=0, updated_at=0, root_conversation_id="", agent_id=link.agent_id
            )
            if link.agent_id not in products:
                products[link.agent_id] = quota_product_for_harness(
                    _resolve_harness_impl(
                        probe,
                        agent_store=self.agent_store,
                        agent_cache=self.agent_cache,
                        preserve_acp_namespace=True,
                    )
                )
            product = products[link.agent_id]
            if product is None:
                continue
            if not link.model and link.agent_id not in default_models:
                default_models[link.agent_id] = _resolve_llm_model(
                    probe, agent_store=self.agent_store, agent_cache=self.agent_cache
                )
            model = link.model or default_models.get(link.agent_id)
            meters[(product, model or "")].add(link.meter)
        return dict(meters)

    def activity(
        self,
        owner: str,
        *,
        range_key: RangeKey = "d7",
        tz: str = "UTC",
        from_date: date | None = None,
        to_date: date | None = None,
        account: str | None = None,
        include_models: bool = False,
        include_chart: bool = False,
        board_accounts: set[str] | None = None,
        board_details: bool = True,
        include_previous: bool = True,
        now: float | None = None,
        record_evidence: bool = True,
        overview: UsageOverview | None = None,
    ) -> dict[str, Any]:
        now = time.time() if now is None else now
        zone = ZoneInfo(tz)
        if overview is None:
            overview = self.overview(
                owner, now=now, include_marks=False, record_evidence=record_evidence
            )
        fees = None
        if (
            account is not None
            and (range_key == "d30" or include_chart)
            and self.preferences is not None
        ):
            preferences = self.preferences.get(owner) or {}
            context = preferences.get("settings", {}).get("usage_context")
            board = context.get("board") if isinstance(context, dict) else None
            fees = board.get("fees") if isinstance(board, dict) else None
        views = {item.id: item for item in overview.accounts}
        workspace = current_workspace_id()
        with self._lock:
            records = {
                key[2]: deepcopy(record)
                for key, record in self._accounts.items()
                if key[:2] == (workspace, owner)
            }
            display_records = [
                (key[2], key[3], deepcopy(record))
                for key, record in self._display.items()
                if key[:2] == (workspace, owner)
            ]
        # Native tiles may be hidden by a linked reading while still owning
        # unclaimed model rows. Keep that remainder available to the board.
        from omnigent.harness_plugins import native_agents

        settings = read_collab_settings(self.preferences, owner)
        tiers = QuotaTiers(
            tight_below_pct=cast(float, overview.tiers["tight_below_pct"]),
            low_below_pct=cast(float, overview.tiers["low_below_pct"]),
            floor_pct=overview.tiers.get("floor_pct"),
        )
        for native in native_agents():
            if native.key not in views:
                views[native.key] = self._native_account(
                    native.key,
                    [item for item in display_records if item[1] == native.key],
                    tiers,
                    settings,
                    now,
                )
        spans = {
            key: range_spans(
                range_key, now, zone, from_date=from_date, to_date=to_date, period=view.period
            )
            for key, view in views.items()
        }
        from omnigent.stores.usage_hours_store import UsageReadLimit
        from omnigent.usage.activity_fold import (
            ActivityFold,
            TotalsFold,
            activity_hosts,
            activity_models,
            board_activity,
        )
        from omnigent.usage.usage_chart import usage_chart

        selected_views = {
            key: view
            for key, view in views.items()
            if (account is None or key == account)
            and (board_accounts is None or key in board_accounts)
        }
        details = (
            account is not None or include_models or (board_accounts is not None and board_details)
        )
        chart_unit = ("hour" if range_key == "today" else "day") if include_chart else None
        folds = {
            key: (
                ActivityFold(
                    spans[key][0], zone, chart_unit, metered_chart=board_accounts is not None
                ),
                ActivityFold(
                    spans[key][1], zone, chart_unit, metered_chart=board_accounts is not None
                )
                if include_previous
                else None,
            )
            for key in selected_views
        }
        model_folds = {key: {} for key in selected_views}
        host_folds = {key: {} for key in selected_views}
        recent = {key: TotalsFold() for key in selected_views}
        recent_failed = set()
        seen = set()
        meters = self._activity_meters(owner)
        hostless = self.hours_store.hostless_accounts(owner) if self.hours_store else set()
        intervals: list[tuple[int, float]] = [(int((now - 86400) // 3600) * 3600, int(now) + 1)]
        if include_previous:
            intervals.extend(
                (span.counted_from, span.until) for key in selected_views for span in spans[key]
            )
        else:
            intervals.extend(
                (spans[key][0].counted_from, spans[key][0].until) for key in selected_views
            )
        merged = []
        for start, until in sorted(intervals):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], until))
            else:
                merged.append((start, until))
        cohort, native_models, native_defaults = self._usage_cohort(
            board_accounts
            if board_accounts is not None
            else {account}
            if account is not None
            else None,
            records,
            meters,
            views,
        )
        attachment_parents = {
            aid: parent
            for aid in records
            if (parent := _attachment_activity_target(aid, records, selected_views)) is not None
        }
        scanned = 0
        for start, until in merged:
            chunks = (
                self.hours_store.read_chunks(
                    owner,
                    start,
                    until,
                    account_ids=cohort,
                    native_models=native_models,
                    include_agents=False,
                )
                if self.hours_store
                else []
            )
            for rows in chunks:
                scanned += getattr(rows, "scanned_count", len(rows))
                if scanned > 400000:
                    raise UsageReadLimit("scan_over_limit")
                projected = attributed_rows(
                    rows,
                    records,
                    meters,
                    list(views),
                    hostless=hostless,
                    native_defaults=native_defaults,
                )
                for key, own in projected.items():
                    target_key = key if key in selected_views else attachment_parents.get(key)
                    if target_key is None or target_key not in selected_views:
                        continue
                    seen.add(target_key)
                    current, previous = folds[target_key]
                    current.add(own)
                    if previous is not None:
                        previous.add(own)
                    active = [
                        row
                        for row in own
                        if int((now - 86400) // 3600) * 3600 <= row.hour_utc <= now
                    ]
                    recent[target_key].add(active)
                    if any(
                        row.hour_utc
                        >= int(now // 3600) * 3600 - (self.mark_settings.recent_hours - 1) * 3600
                        and (row.failed or 0) > 0
                        for row in own
                    ):
                        recent_failed.add(target_key)
                    if details:
                        for row in own:
                            if current.span.counted_from <= row.hour_utc < current.span.until:
                                for values, value in (
                                    (model_folds[target_key], row.model),
                                    (host_folds[target_key], row.host_id),
                                ):
                                    if value not in values:
                                        values[value] = TotalsFold()
                                    values[value].add([row])
        result = []
        overview_ids = {item.id for item in overview.accounts}
        for key, view in selected_views.items():
            if key not in overview_ids and key not in seen:
                continue
            current, previous = folds[key]
            before: dict[str, Any] = (
                previous.result() if previous is not None else {"series": [], "mark": None}
            )
            counts = recent[key].result()
            rate = counts["failure_pct"]
            mark = None
            if (
                view.freshness == "fresh"
                and key in recent_failed
                and (counts["requests"] or 0) >= self.mark_settings.min_requests
                and rate is not None
                and rate >= self.mark_settings.notice_pct
            ):
                level = (
                    "down"
                    if rate >= self.mark_settings.down_pct
                    else "serious"
                    if rate >= self.mark_settings.serious_pct
                    else "notice"
                )
                mark = {
                    "level": level,
                    "requests": counts["requests"],
                    "failed": counts["failed"],
                    "rate": rate,
                }
            item: dict[str, Any] = {
                "account": key,
                **current.result(),
                "error_mark": mark,
                "previous": before if before["series"] else None,
            }
            monthly_fee = fees.get(key) if isinstance(fees, dict) else None
            tokens = item["totals"]["tokens"]
            if (
                isinstance(monthly_fee, (int, float))
                and not isinstance(monthly_fee, bool)
                and 0 <= monthly_fee <= 1e9
            ):
                if range_key == "d30" and item["totals"]["tokens_complete"] and tokens:
                    item["fee_per_million"] = monthly_fee * 1_000_000 / tokens
                if include_chart:
                    elapsed = current.span.until - current.span.requested_from
                    item["chart_fee"] = monthly_fee * elapsed / (30 * 86400)
            if current.chart is not None and board_accounts is None and previous is not None:
                item["chart"] = usage_chart(
                    current.chart,
                    previous.chart,
                    mark=item["mark"],
                    previous_mark=before["mark"],
                )
            if details:
                item["models"] = activity_models(model_folds[key], item["totals"])
                item["hosts"] = activity_hosts(host_folds[key], item["totals"])
            result.append(item)
        payload: dict[str, Any] = {
            "generated_at": now,
            "range": range_key,
            "tz": tz,
            "accounts": result,
        }
        if board_accounts is not None and board_details:
            keys = [item["account"] for item in result]
            payload["board"] = board_activity(
                [folds[key] for key in keys],
                [model_folds[key] for key in keys],
                [host_folds[key] for key in keys],
            )
        return payload

    @staticmethod
    def _usage_cohort(
        requested, records, meters, views, relations=None, *, ambiguity_records=None
    ):
        # Overview gives native tiles distinct IDs when a reported account
        # takes the plain product ID. The scan and projection share that default.
        native_defaults = ambiguous_native_targets(
            records if ambiguity_records is None else ambiguity_records
        )
        native_defaults.update(
            {
                view.product: view.id
                for view in views.values()
                if view.kind == "native" and view.product is not None and view.id != view.product
            }
        )
        if requested is None:
            return None, {}, native_defaults
        cohort = requested | {
            item.account_id
            for item in (relations or {}).values()
            if item.parent_account_id in requested
        }
        requested_targets = dict.fromkeys(requested)
        for aid in records:
            if _attachment_activity_target(aid, records, requested_targets) is not None:
                cohort.add(aid)
        linked = native_activity_targets(records, native_defaults)
        native_models = {}
        for product in set(linked) | {product for product, _ in meters} | set(views):
            default = linked.get(product, product)
            default_selected = default in cohort
            exceptions = set()
            for (meter_product, model), matches in meters.items():
                if meter_product != product or not matches:
                    continue
                meter = next(iter(matches)) if len(matches) == 1 else None
                target = (
                    meter
                    if meter and (meter in records or meter in views or meter == product)
                    else native_defaults.get(product, product)
                )
                if (target in cohort) != default_selected:
                    exceptions.add(model)
            if default_selected or exceptions:
                native_models[product] = (default_selected, exceptions)
        return cohort, native_models, native_defaults

    def analysis(self, owner: str, **options: Any) -> UsageAnalysisView:
        result = self._analysis(owner, **options)
        assert isinstance(result, UsageAnalysisView)
        return result

    def analysis_reader(self, owner: str, **options: Any):
        from omnigent.usage.analysis import AnalysisReader

        result = self._analysis(owner, stream=True, **options)
        assert isinstance(result, AnalysisReader)
        return result

    def _analysis(
        self,
        owner: str,
        *,
        range_key: RangeKey = "d7",
        tz: str = "UTC",
        from_date: date | None = None,
        to_date: date | None = None,
        account: str | None = None,
        account_ids: set[str] | None = None,
        detail_pool: str | None = None,
        now: float | None = None,
        previous: bool = False,
        stream: bool = False,
        hosts: set[str] | None = None,
        span_override: Span | None = None,
        chunk_size: int = 2000,
    ):
        """Read one bounded analysis window with serve pool attribution.

        The read reuses the same owner scope, attribution identities and
        deduplicated rows as :meth:`activity`, then joins the stored immutable
        pool relations onto them. It never rewrites ``usage_hours``: a row is
        either proven pool usage (a ``usage`` channel at or after its effective
        boundary) or stays at its parent, and a pool's own rows are totalled
        per destination/channel so two pools under one parent never share a
        parent's actual usage.

        :param owner: The authenticated owner whose usage is read.
        :param range_key: The named calendar range, or ``custom`` with dates.
        :param tz: Zone the calendar range is resolved in.
        :param from_date: First local day of a ``custom`` range.
        :param to_date: Last local day of a ``custom`` range.
        :param account: Restrict the returned rows and totals to one account.
        :param account_ids: Restrict to these parent tiles before the row bound.
        :param now: Reference time; injectable for tests.
        :returns: The bounded, typed analysis view.
        :raises ValueError: For an invalid range, zone or an empty span.
        """
        from omnigent.harness_plugins import native_agents

        requested = (
            account_ids if account_ids is not None else {account} if account is not None else None
        )
        now = time.time() if now is None else now
        zone = ZoneInfo(tz)
        overview = self.overview(owner, now=now, include_marks=False, record_evidence=False)
        views = {item.id: item for item in overview.accounts}
        workspace = current_workspace_id()
        with self._lock:
            records = {
                key[2]: deepcopy(record)
                for key, record in self._accounts.items()
                if key[:2] == (workspace, owner)
            }
            display_records = [
                (key[2], key[3], deepcopy(record))
                for key, record in self._display.items()
                if key[:2] == (workspace, owner)
            ]
        settings = read_collab_settings(self.preferences, owner)
        tiers = QuotaTiers(
            tight_below_pct=cast(float, overview.tiers["tight_below_pct"]),
            low_below_pct=cast(float, overview.tiers["low_below_pct"]),
            floor_pct=overview.tiers.get("floor_pct"),
        )
        for native in native_agents():
            if native.key not in views:
                views[native.key] = self._native_account(
                    native.key,
                    [item for item in display_records if item[1] == native.key],
                    tiers,
                    settings,
                    now,
                )
        relations = self.pool_store.read_map(owner) if self.pool_store is not None else {}
        spans = {}
        for key, view in views.items():
            parent = relations[key].parent_account_id if key in relations else key
            current_span, previous_span = (
                (span_override, span_override)
                if span_override is not None
                else range_spans(
                    range_key,
                    now,
                    zone,
                    from_date=from_date,
                    to_date=to_date,
                    period=views.get(parent, view).period,
                )
            )
            spans[key] = previous_span if previous else current_span
        selected_spans = {
            key: value
            for key, value in spans.items()
            if requested is None
            or key in requested
            or (key in relations and relations[key].parent_account_id in requested)
        }
        if selected_spans:
            span = Span.starting(
                min(value.requested_from for value in selected_spans.values()),
                max(value.until for value in selected_spans.values()),
            )
        else:
            current_span, previous_span = (
                (span_override, span_override)
                if span_override is not None
                else range_spans(range_key, now, zone, from_date=from_date, to_date=to_date)
            )
            span = previous_span if previous else current_span
        if span_override is not None:
            span = span_override
            spans = dict.fromkeys(spans, span)
            selected_spans = dict.fromkeys(selected_spans, span)
        since, until, _, clamped = bounded_span(span.requested_from, span.until)
        non_usage = {key for key, relation in relations.items() if relation.channel != "usage"}
        usage_records = {key: value for key, value in records.items() if key not in non_usage}
        meters = {
            key: matches - non_usage for key, matches in self._activity_meters(owner).items()
        }
        cohort, native_models, native_defaults = self._usage_cohort(
            requested, usage_records, meters, views, relations, ambiguity_records=records
        )
        hostless = self.hours_store.hostless_accounts(owner) if self.hours_store else set()
        cost_classes = (
            self.pricing_store.class_defaults(owner, list(views.values()))
            if self.pricing_store
            else {}
        )

        def project(
            rows,
            truncated=False,
            *,
            span=span,
            spans=spans,
            selected_spans=selected_spans,
            since=since,
            clamped=clamped,
            lightweight: bool = False,
        ):
            projected = attributed_rows(
                [row for row in rows if row.account_id not in non_usage],
                usage_records,
                meters,
                list(views),
                hostless=hostless - non_usage,
                native_defaults=native_defaults,
            )
            selected = [
                replace(
                    item,
                    account_id=target,
                    agent=item.account_id.removeprefix("native:") if stream else item.agent,
                )
                if item.account_id.startswith("native:")
                else item
                for target, group in projected.items()
                for item in group
            ]
            selected.extend(
                row for row in rows if row.account_id in non_usage and row.account_id in records
            )
            selected = [
                row
                for row in selected
                if (row_span := spans.get(row.account_id, span)).counted_from
                <= row.hour_utc
                < row_span.until
            ]
            selected.sort(
                key=lambda item: (item.hour_utc, item.account_id, item.model, item.host_id)
            )
            projection = attribute_rows(selected, relations, views)
            if requested is not None:
                # The filter names tiles and their proven destinations.
                visible = [
                    item
                    for item in projection.rows
                    if item.account_id in requested or item.parent_account_id in requested
                ]
                projection = PoolProjection(rows=visible, partial=projection.partial)
            if lightweight:
                catalog = []
                parents = []
                projected_account_ids = []
                pool_keys = []
            else:
                catalog = pool_catalog(list(relations.values()), views)
                if requested is not None:
                    catalog = [item for item in catalog if item.parent_account_id in requested]
                parents = sorted({item.parent_account_id for item in projection.rows})
                projected_account_ids = sorted({item.account_id for item in projection.rows})
                pool_keys = sorted(
                    {
                        (item.parent_account_id, item.pool_id, item.account_id, item.channel)
                        for item in projection.rows
                        if item.pool_id is not None and (item.pool_money or item.pool_usage)
                    }
                )
            result = UsageAnalysisView(
                generated_at=now,
                account_cost_classes=cost_classes,
                range=range_key,
                tz=tz,
                span=AnalysisSpan(
                    requested_from=span.requested_from,
                    counted_from=since if clamped else span.counted_from,
                    until=span.until,
                    approx=span.approx or clamped,
                ),
                account_spans={
                    key: AnalysisSpan(
                        requested_from=value.requested_from,
                        counted_from=max(since, value.counted_from),
                        until=value.until,
                        approx=value.approx or value.counted_from < since,
                    )
                    for key, value in selected_spans.items()
                },
                pool_catalog=catalog,
                rows=[item.view() for item in projection.rows],
                accounts=[
                    AnalysisAccountTotal(
                        account_id=value,
                        totals=analysis_totals(
                            [
                                item.row
                                for item in projection.rows
                                if item.account_id == value and item.contributes_money
                            ],
                            [
                                item.row
                                for item in projection.rows
                                if item.account_id == value and item.contributes_usage
                            ],
                        ),
                    )
                    for value in projected_account_ids
                ],
                parents=[
                    AnalysisParentTotal(
                        parent_account_id=value,
                        totals=analysis_totals(
                            projection.parent_money(value), projection.parent_usage(value)
                        ),
                    )
                    for value in parents
                ],
                pools=[
                    PoolTotalView(
                        parent_account_id=parent,
                        pool_id=cast(str, pool),
                        account_id=account_id,
                        channel=cast(str, channel),
                        totals=analysis_totals(
                            projection.pool_rows(
                                parent, cast(str, pool), account_id, cast(str, channel)
                            ),
                            projection.pool_usage(
                                parent, cast(str, pool), account_id, cast(str, channel)
                            ),
                        ),
                    )
                    for parent, pool, account_id, channel in pool_keys
                ],
                unmapped=AnalysisUnmapped() if lightweight else projection.unmapped(),
                truncated=truncated,
                partial=projection.partial or clamped or truncated,
                row_limit=MAX_ANALYSIS_ROWS,
            )
            if account is not None and detail_pool is not None:
                from omnigent.usage.analysis import pool_activity

                result.pool_activity = pool_activity(projection, result, account, detail_pool)
            return result

        if stream:
            from omnigent.usage.analysis import AnalysisReader

            def make_reader(read_span):
                first, end, _, read_clamped = bounded_span(
                    read_span.requested_from, read_span.until
                )

                def render(rows, *, lightweight: bool = False):
                    return project(
                        rows,
                        span=read_span,
                        spans=dict.fromkeys(spans, read_span),
                        selected_spans=dict.fromkeys(selected_spans, read_span),
                        since=first,
                        clamped=read_clamped,
                        lightweight=lightweight,
                    )

                def chunks(*, include_agents=True):
                    if self.hours_store is not None:
                        for rows in self.hours_store.read_chunks(
                            owner,
                            first,
                            end,
                            account_ids=cohort,
                            native_models=native_models,
                            hosts=hosts,
                            chunk_size=chunk_size,
                            include_agents=include_agents,
                        ):
                            yield render(rows, lightweight=True), rows

                return AnalysisReader(render([], lightweight=False), chunks, make_reader)

            return make_reader(span)
        if self.hours_store is not None:
            rows, truncated = self.hours_store.read_bounded(
                owner,
                since,
                until,
                MAX_ANALYSIS_ROWS,
                account_ids=cohort,
                native_models=native_models,
            )
        else:
            rows, truncated = [], False
        return project(rows, truncated)

    def issues(
        self, owner: str, *, now: float | None = None, **range_options: Any
    ) -> dict[str, Any]:
        now = time.time() if now is None else now
        activity = self.activity(owner, now=now, **range_options)
        failures = []
        unpriced = []
        sources = []
        workspace = current_workspace_id()
        with self._lock:
            records = [
                (key[2], deepcopy(record))
                for key, record in self._accounts.items()
                if key[:2] == (workspace, owner)
            ]
        amounts = {item["account"]: item for item in activity["accounts"]}
        for account, item in amounts.items():
            value = item["totals"]
            if value["failed"]:
                failures.append({"account": account, **value})
            for model in item.get("models", []):
                if model["unpriced"]:
                    unpriced.append({"account": account, **model})
        for account, record in records:
            item = amounts.get(account)
            if item is None:
                continue
            span = item["span"]
            for entry in record.get("report_log") or []:
                if span["counted_from"] <= entry["at"] < span["until"]:
                    sources.append({"account": account, **entry})
            read_at = record.get("read_at")
            if (
                read_at is not None
                and now - read_at > 3600
                and (span["until"] >= now or span["counted_from"] <= read_at < span["until"])
            ):
                sources.append({"account": account, "kind": "silent", "at": read_at})
        return {"failures": failures, "unpriced_models": unpriced, "source_reports": sources}

    def usage_issues(self, owner: str, *, now: float | None = None) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        recent = self.activity(owner, range_key="h24", now=now)
        issues = []
        for item in recent["accounts"]:
            mark = item["error_mark"]
            if mark is not None:
                issues.append(
                    {
                        "account": item["account"],
                        "level": mark["level"],
                        "what": "failures",
                        "last_at": item["totals"]["last_at"],
                    }
                )
            if item["totals"]["unpriced"]:
                issues.append(
                    {
                        "account": item["account"],
                        "level": "notice",
                        "what": "unpriced",
                        "last_at": item["totals"]["last_at"],
                    }
                )
        with self._lock:
            for (workspace, user, account), record in self._accounts.items():
                if (workspace, user) != (current_workspace_id(), owner):
                    continue
                last_at = record.get("read_at")
                latest = (record.get("report_log") or [None])[-1]
                if latest and latest["at"] > (last_at or 0):
                    issues.append(
                        {
                            "account": account,
                            "level": "notice",
                            "what": latest["kind"],
                            "last_at": latest["at"],
                        }
                    )
                if last_at is not None and now - last_at > 3600:
                    issues.append(
                        {
                            "account": account,
                            "level": "notice",
                            "what": "silent",
                            "last_at": last_at,
                        }
                    )
        return issues

    def tile_lines(
        self,
        owner: str,
        *,
        now: float | None = None,
        settings=None,
        choice_state=None,
        readings: dict[str, UsageAccountView] | None = None,
    ) -> dict:
        from dataclasses import asdict

        from omnigent.models.model_reference import canonical_pool_values
        from omnigent.server.model_resolution import read_provider_groups
        from omnigent.server.session_choice import TileLimits, tile_line

        now = time.time() if now is None else now
        if settings is None:
            settings = read_collab_settings(self.preferences, owner).session_choice
        if readings is None:
            readings = self.pool_readings(QuotaContext(owner, None), now=now)
        if choice_state is not None:
            readings = choice_state.quota_readings(owner, readings, now)
        floors = self.preferences.choice_floor_off(owner) if self.preferences else {}
        groups = read_provider_groups(self.preferences, owner)
        limits = canonical_pool_values(settings.limits, groups)
        floors = canonical_pool_values(floors, groups)
        return {
            "schema": 1,
            "generated_at": now,
            "tiles": {
                tile: asdict(
                    tile_line(
                        limits.get(tile, TileLimits()),
                        readings.get(tile),
                        floors.get(tile),
                        now,
                    )
                )
                for tile in sorted(readings.keys() | limits.keys())
            },
        }

    def pool_readings(
        self,
        context: QuotaContext,
        *,
        now: float | None = None,
        record_evidence: bool = True,
        settings: Any = None,
    ) -> dict[str, UsageAccountView]:
        """Read quota windows and reset data for selection."""
        from omnigent.models.model_reference import canonical_pool
        from omnigent.server.model_resolution import read_provider_groups

        now = time.time() if now is None else now
        groups = read_provider_groups(self.preferences, context.owner_id)
        if settings is None:
            settings = read_collab_settings(self.preferences, context.owner_id)
        elif not hasattr(settings, "session_choice"):
            owner_settings = read_collab_settings(self.preferences, context.owner_id)
            settings = replace(owner_settings, session_choice=settings)
        result: dict[str, UsageAccountView] = {}
        # Selection reads no error marks; skip the 24-hour activity fold behind them.
        for tile in self.overview(
            context.owner_id,
            now=now,
            include_marks=False,
            record_evidence=record_evidence,
            host_id=context.host_id,
            settings=settings,
        ).accounts:
            pool = canonical_pool(tile.id, groups)
            previous = result.get(pool)
            if previous is not None and tile.state == "disabled" and previous.state != "disabled":
                continue
            if tile.state == "disabled":
                # The selector still needs the disabled marker, without the historical windows.
                tile.windows = []
                tile.balances = []
                tile._retained_windows.clear()
                tile._pool_observations = None
            elif previous is not None and previous.state == "disabled":
                previous = None
            elif (
                previous is not None
                and context.host_id is not None
                and previous.source_host is None
                and tile.source_host is not None
            ):
                continue
            if previous and previous._pool_observations and tile._pool_observations:
                previous_fresh, previous_at = previous._pool_observations
                fresh, observed_at = tile._pool_observations
                tile._pool_observations = (
                    previous_fresh or fresh,
                    max(previous_at or 0, observed_at or 0) or None,
                )
            result[pool] = tile
        return result

    def _staggered_krill_windows(
        self,
        record: dict[str, Any],
        windows: list[UsageWindow],
        accounts: Sequence[tuple[str, dict[str, Any]]],
        now: float,
    ) -> list[UsageWindow]:
        # The gateway publishes one summary and hashed card destinations with the
        # same source and quota observation. The summary's earliest reset cannot
        # describe the amount or duration of the card that will actually be usable.
        if record.get("source") != "krill":
            return windows
        aggregate = next(
            (
                w
                for w in windows
                if w.id == "card" and w.kind == "other" and w.window_minutes is None
            ),
            None,
        )
        if aggregate is None:
            return windows
        projected = [window for window in windows if window is not aggregate]
        if self._freshness(record, now) != "fresh":
            return projected

        observed = record.get("read_at")
        cards: list[tuple[float, str, float, float, UsageWindow]] = []
        for account_id, item in accounts:
            if (
                item is record
                or item.get("source") != "krill"
                or item.get("read_at") != observed
                or not _GATEWAY_CARD_ID.fullmatch(account_id)
                or self._freshness(item, now) != "fresh"
                or _silent_account(item, now)
            ):
                continue
            raw = item.get("report")
            if raw is None:
                continue
            card = next(
                (w for w in _account_windows(item, parse_usage_report(raw)) if w.id == "card"),
                None,
            )
            if (
                card is not None
                and card.kind in {"weekly", "monthly"}
                and card.resets_at is not None
                and card.resets_at > now
                and card.used_value is not None
                and card.limit_value is not None
                and card.limit_value > 0
                and card.unit == aggregate.unit
            ):
                timing = (item.get("window_readings") or {}).get("card")
                if timing is not None and (
                    timing.get("captured_at") != observed or not _window_reading_fresh(timing, now)
                ):
                    continue
                cards.append((card.resets_at, account_id, card.used_value, card.limit_value, card))

        available = [card for card in cards if card[2] < card[3]]
        has_usable = bool(available)
        if not has_usable and (
            cards
            and aggregate.used_value is not None
            and aggregate.limit_value is not None
            and math.isclose(sum(card[2] for card in cards), aggregate.used_value)
            and math.isclose(sum(card[3] for card in cards), aggregate.limit_value)
        ):
            available = cards
        if available:
            selected = min(
                available,
                key=lambda card: (
                    (card[0], card[2] / card[3], card[1]) if has_usable else (card[0], card[1])
                ),
            )[4]
            projected.append(
                selected.model_copy(
                    update={
                        "window_minutes": selected.window_minutes or _KIND_MINUTES[selected.kind],
                        "percent_used": _quota_window_inputs(selected, now)[0],
                        "group": aggregate.group,
                    }
                )
            )
        return projected

    def _pool_observations(
        self, records: list[dict[str, Any]], now: float
    ) -> tuple[bool, float | None]:
        """Describe pool freshness without changing its primary or retained windows."""
        return (
            any(self._freshness(item, now) == "fresh" for item in records),
            max(
                (
                    float(item.get("reserve_read_at") or item["read_at"])
                    for item in records
                    if item.get("read_at") is not None
                ),
                default=None,
            ),
        )

    def _native_account(
        self,
        product: str,
        records: list[tuple[str | None, str, dict[str, Any]]],
        tiers: QuotaTiers,
        settings: Any,
        now: float,
        *,
        account_id: str | None = None,
        source_host: str | None = None,
    ) -> UsageAccountView:
        newest = max(records, key=lambda item: item[2].get("read_at") or 0, default=None)
        record = (
            newest[2]
            if newest is not None
            else {
                "snapshot": None,
                "read_at": None,
                "last_attempt_status": None,
                "reset_marks": {},
            }
        )
        snapshot = record.get("snapshot") or {}
        windows = _native_windows(snapshot, product) if snapshot else []
        view = self._account_view(
            account_id=account_id or product,
            kind="native",
            record=record,
            windows=windows,
            tiers=tiers,
            settings=settings,
            now=now,
            product=product,
            display_name=snapshot.get("display_name") or product,
        )
        if source_host is not None:
            view.source_host = source_host
        view._pool_observations = self._pool_observations([item for _, _, item in records], now)
        view.hosts = [
            UsageHostView(
                host_id=host_id or "",
                name=self._host_name(host_id),
                read_at=item.get("read_at"),
                observed_at=item.get("read_at"),
                freshness=self._freshness(item, now),
                windows=self._window_views(
                    _native_windows(item.get("snapshot") or {}, product),
                    self._freshness(item, now) == "fresh",
                    now,
                    tiers,
                    None,
                )[0],
            )
            for host_id, _, item in sorted(records, key=lambda entry: entry[0] or "")
        ]
        return view

    def _reported_account(
        self,
        account_id: str,
        record: dict[str, Any],
        native_records: list[tuple[str | None, str, dict[str, Any]]],
        tiers: QuotaTiers,
        settings: Any,
        now: float,
        accounts: Sequence[tuple[str, dict[str, Any]]],
        *,
        host_names: dict[str, str],
    ) -> UsageAccountView:
        raw = record.get("report")
        report = parse_usage_report(raw) if raw is not None else None
        latest_native = max(
            native_records, key=lambda item: item[2].get("read_at") or 0, default=None
        )
        base_record = record
        target_weekly = _board_weekly_id(report)
        product_name = str(record["product"]) if record.get("product") is not None else ""
        reported_windows = _account_windows(record, report) if report is not None else []
        if (
            report is not None
            and reported_windows
            and (
                latest_native is None
                or (record.get("read_at") or 0) >= (latest_native[2].get("read_at") or 0)
            )
        ):
            windows = reported_windows
        elif latest_native is not None:
            base_record = latest_native[2]
            windows = _map_native_weekly_window(
                _native_windows(latest_native[2].get("snapshot") or {}, product_name),
                product_name,
                target_weekly,
            )
        else:
            windows = reported_windows
        raw_windows = windows
        if base_record is record:
            windows = self._staggered_krill_windows(record, windows, accounts, now)
        extra_retained: list[dict[str, Any]] = []
        if base_record is not record and isinstance(record.get("last_windows"), dict):
            extra_retained.append(record["last_windows"])
        elif base_record is not record and report is not None and report.windows:
            rec_read_at = record.get("read_at")
            if isinstance(rec_read_at, (int, float)) and not isinstance(rec_read_at, bool):
                extra_retained.append(
                    {
                        w.id: {
                            "window": w.model_dump(mode="json", exclude_none=True),
                            "read_at": float(rec_read_at),
                        }
                        for w in report.windows
                    }
                )
        if product_name:
            for _, _, native_rec in native_records:
                translated = _translated_native_last_windows(
                    native_rec, product_name, target_weekly
                )
                if translated:
                    extra_retained.append(translated)
        view = self._account_view(
            account_id=account_id,
            kind="account",
            record=base_record,
            windows=windows,
            tiers=tiers,
            settings=settings,
            now=now,
            product=record.get("product"),
            display_name=(report.display_name if report else None) or account_id,
            extra_last_windows=extra_retained or None,
        )
        view.last_activity_at = record.get("last_activity_read_at")
        if raw_windows is not windows:
            # The last aggregate has no usable reserve clock if all card reports are missing.
            view._retained_windows.pop("card", None)
        if _record_is_archived(record):
            view.state = "archived"
            archived_reason = record.get("archived_reason")
            view.reason = (
                str(archived_reason)
                if isinstance(archived_reason, str) and archived_reason
                else "archived"
            )
            view.pace_pct = None
            view.deciding_window = None
            view.freshness = "old" if view.read_at is not None else "none"
        elif _silent_account(record, now) and (
            base_record is record or _silent_account(base_record, now)
        ):
            view.state = "disabled"
            view.reason = "silent_account"
            view.pace_pct = None
            view.deciding_window = None
            view.freshness = "old" if view.read_at is not None else "none"
        quota_records = [item for _, _, item in native_records]
        if report is not None:
            view.plan = report.plan
            view.band = report.band
            view.details_url = str(report.details_url) if report.details_url else None
            view.renews_at = report.renews_at
            if report.windows:
                quota_records.append(record)
        if isinstance(report, UsageReportV2):
            view.balances = report.balances
            section = (record.get("sections") or {}).get("balances") or {}
            view.balance_read_at = section.get("read_at")
            view.balance_freshness = self._freshness(section, now)
            view.source_type = report.source_type
            if report.balances:
                quota_records.append(section)
        view._pool_observations = self._pool_observations(quota_records, now)
        view.source = record.get("source")
        view.source_at = record.get("source_at")
        sections = record.get("sections") or {}
        window_reading = sections.get("windows", record)
        host_id = window_reading.get("host_id", record.get("host_id"))
        balance_reading = sections.get("balances") or {}
        balance_host = balance_reading.get("host_id", record.get("host_id"))
        host_readings = {
            native_host: (
                native_record,
                _native_windows(native_record.get("snapshot") or {}, str(record["product"])),
            )
            for native_host, _, native_record in native_records
        }
        window_at = window_reading.get("read_at")
        if report is not None and isinstance(host_id, str) and window_at is not None:
            native_record = host_readings.get(host_id, ({}, []))[0]
            if window_at >= (native_record.get("read_at") or 0):
                host_readings[host_id] = (
                    window_reading | {"window_readings": record.get("window_readings")},
                    _account_windows(record, report),
                )
        if isinstance(balance_host, str) and balance_reading.get("read_at") is not None:
            host_readings.setdefault(balance_host, ({}, []))
        view.hosts = []
        for reporting_host, (reading, windows) in sorted(
            host_readings.items(),
            key=lambda entry: entry[0] or "",
        ):
            freshness = self._freshness(reading, now)
            read_at = reading.get("read_at")
            observed_at = read_at
            observation_freshness = freshness
            if reporting_host == balance_host and (balance_reading.get("read_at") or 0) > (
                read_at or 0
            ):
                observed_at = balance_reading["read_at"]
                observation_freshness = self._freshness(balance_reading, now)
            view.hosts.append(
                UsageHostView(
                    host_id=reporting_host or "",
                    name=self._host_name(reporting_host, host_names),
                    read_at=read_at,
                    observed_at=observed_at,
                    freshness=observation_freshness,
                    windows=self._window_views(
                        windows,
                        freshness == "fresh",
                        now,
                        tiers,
                        None,
                        readings=reading.get("window_readings"),
                    )[0],
                )
            )
        return view

    def _account_view(
        self,
        *,
        account_id: str,
        kind: Literal["native", "account"],
        record: dict[str, Any],
        windows: list[UsageWindow],
        tiers: QuotaTiers,
        settings: Any,
        now: float,
        product: str | None,
        display_name: str,
        extra_last_windows: list[dict[str, Any]] | None = None,
    ) -> UsageAccountView:
        freshness = self._freshness(record, now)
        fresh = freshness == "fresh"
        product = product if isinstance(product, str) else None
        deciding = (
            settings.quota_period(product) or record.get("pinned_window")
            if product
            else record.get("pinned_window")
        )
        window_views, quota = self._window_views(
            windows, fresh, now, tiers, deciding, readings=record.get("window_readings")
        )
        if product == "antigravity":
            timings = record.get("window_readings") or {}
            for window in window_views:
                timing = timings.get(window.id) or record
                window._fresh_until = _finite_number(timing.get("fresh_until"))
        status = record.get("last_attempt_status")
        reason = None
        state = quota.state if fresh else "unknown"
        deciding_window = quota.deciding_window if fresh else None
        pace_pct = quota.pace_pct if fresh else None
        if record.get("read_at") is None and status is None:
            reason = "no_report"
        elif status == "unavailable":
            reason = "empty_report"
        elif not fresh:
            reason = "stale_report"
        elif not windows:
            state = "unknown"
            reason = "empty_report"
        period = period_of(windows, now) if record.get("read_at") is not None else None
        period_view = None
        if period is not None:
            start = period.start
            moved_from = None
            mark = (record.get("reset_marks") or {}).get(period.window_id)
            selected = next((window for window in windows if window.id == period.window_id), None)
            if mark is not None:
                moved_from = mark.get("moved_from")
                if selected is not None and float(selected.resets_at or 0) > now:
                    start = float(mark["start"])
            period_view = UsagePeriodView(start=start, days=period.days, moved_from=moved_from)
        read_at = record.get("read_at")
        selected_view = next(
            (window for window in window_views if window.id == (deciding or deciding_window)),
            None,
        )
        if selected_view is not None and selected_view._read_at is not None:
            read_at = selected_view._read_at
        view = UsageAccountView(
            id=account_id,
            kind=kind,
            display_name=display_name,
            product=product,
            state=state,
            reason=reason,
            deciding_window=deciding_window,
            pace_pct=pace_pct,
            read_at=read_at,
            age_s=max(0.0, now - read_at) if read_at is not None else None,
            freshness=freshness,
            period=period_view,
            windows=window_views,
            models=(record.get("report") or {}).get("models") or [],
        )
        merged_last: dict[str, dict[str, Any]] = {}
        sources: list[Any] = [record.get("last_windows")]
        if extra_last_windows:
            sources.extend(extra_last_windows)
        for source_map in sources:
            if not isinstance(source_map, dict):
                continue
            for wid, entry in source_map.items():
                if not isinstance(entry, dict):
                    continue
                prev = merged_last.get(wid)
                if prev is None or float(entry.get("read_at") or 0) >= float(
                    prev.get("read_at") or 0
                ):
                    merged_last[wid] = entry
        if merged_last:
            present = {
                item.id
                for item in window_views
                if item.remaining_pct is not None and not item.past_reset
            }
            retained: dict[str, tuple[UsageWindowView, float]] = {}
            for wid, entry in merged_last.items():
                if wid in present:
                    continue
                raw_window = entry.get("window")
                entry_read_at = entry.get("read_at")
                if not isinstance(raw_window, dict) or not isinstance(entry_read_at, (int, float)):
                    continue
                try:
                    parsed = UsageWindow.model_validate(raw_window)
                except ValidationError:
                    continue
                views, _ = self._window_views([parsed], False, now, tiers, None)
                if views and not views[0].past_reset and views[0].remaining_pct is not None:
                    retained[wid] = (views[0], float(entry_read_at))
            if retained:
                view._retained_windows = retained
        return view

    @staticmethod
    def _freshness(record: dict[str, Any], now: float) -> Literal["fresh", "old", "none"]:
        read_at = record.get("read_at")
        if read_at is None:
            return "none"
        if record.get("last_attempt_status") != "available":
            return "old"
        readings = record.get("window_readings")
        if readings:
            return (
                "fresh"
                if any(_window_reading_fresh(reading, now) for reading in readings.values())
                else "old"
            )
        return (
            "fresh"
            if _fresh({"captured_at": read_at, "fresh_until": record.get("fresh_until")}, now)
            else "old"
        )

    @staticmethod
    def _window_views(
        windows: list[UsageWindow],
        fresh: bool,
        now: float,
        tiers: QuotaTiers,
        deciding: str | None,
        *,
        readings: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[list[UsageWindowView], AgentQuota]:
        readings = readings or {}
        timed_ids = set(readings)
        fresh_ids = {
            wid for wid, reading in readings.items() if _window_reading_fresh(reading, now)
        }
        if fresh:
            fresh_ids |= {window.id for window in windows if window.id not in timed_ids}
        timestamps = {wid: float(reading["captured_at"]) for wid, reading in readings.items()}
        return build_window_views(
            windows,
            fresh,
            now,
            tiers,
            deciding,
            fresh_window_ids=fresh_ids,
            window_timestamps=timestamps,
            timed_window_ids=timed_ids,
        )

    def _host_name(self, host_id: str | None, names: dict[str, str] | None = None) -> str:
        if host_id is None:
            return "Global"
        if names is not None and host_id in names:
            return names[host_id]
        if self.host_store is not None:
            reads = quota_reads()
            key = (id(self.host_store), host_id)
            if reads is not None and key in reads.host_names:
                return reads.host_names[key]
            try:
                host = self.host_store.get_host(host_id)
                if host is not None:
                    if reads is not None:
                        reads.host_names[key] = host.name
                    if names is not None:
                        names[host_id] = host.name
                    return host.name
            except Exception:
                _logger.warning("Could not read usage host %s", host_id, exc_info=True)
        return host_id

    @staticmethod
    def _merge_hydrated_record(
        current: dict[str, Any] | None,
        stored: dict[str, Any],
        good_fields: tuple[str, ...],
    ) -> dict[str, Any]:
        if current is None:
            return stored
        merged = deepcopy(current)
        if float(stored.get("last_attempt_at") or 0) >= float(current.get("last_attempt_at") or 0):
            for field in (
                "last_attempt_at",
                "last_attempt_status",
                "routing_snapshot",
                "project_snapshot",
                "product",
                "host_id",
                "report_log",
                "has_activity",
                "activity_schema_version",
                "activity_writer",
            ):
                if field in stored:
                    merged[field] = deepcopy(stored[field])
        if stored.get(good_fields[0]) is not None and (
            current.get(good_fields[0]) is None
            or float(stored.get("read_at") or 0) >= float(current.get("read_at") or 0)
        ):
            for field in good_fields:
                merged[field] = deepcopy(stored.get(field))
        stored_last = stored.get("last_windows")
        if isinstance(stored_last, dict):
            merged_last = deepcopy(merged.get("last_windows") or {})
            for wid, entry in stored_last.items():
                if not isinstance(entry, dict):
                    continue
                prev = merged_last.get(wid)
                if prev is None or float(entry.get("read_at") or 0) >= float(
                    prev.get("read_at") or 0
                ):
                    merged_last[wid] = deepcopy(entry)
            if merged_last:
                merged["last_windows"] = _bound_last_windows(merged_last)
        return merged

    def _hydrate(self, owner: str, *, required: bool = False) -> bool:
        # A reader loading a snapshot must not expose half-loaded writer authority.
        with self._hydration_lock:
            return self._hydrate_locked(owner, required=required)

    def _hydrate_locked(self, owner: str, *, required: bool) -> bool:
        if self.snapshot_store is None:
            return True
        scope = (current_workspace_id(), owner)
        with self._lock:
            if scope in self._hydrated:
                return True
        try:
            rows = self.snapshot_store.read(owner)
        except Exception:
            _logger.warning("Could not hydrate usage readings for %s", owner, exc_info=True)
            if required:
                raise UsageStorageUnavailableError("Usage account storage unavailable") from None
            return False
        with self._lock:
            for storage_key, record in rows.items():
                if record.get("schema_version") != 1:
                    continue
                dirty_key = (scope[0], owner, storage_key)
                self._persisted_windows[dirty_key] = self._window_signature(record)
                if storage_key.startswith("usage.account."):
                    account_id = record.get("account_id") or storage_key.removeprefix(
                        "usage.account."
                    )
                    key = (scope[0], owner, account_id)
                    merged_account = _merge_account_records(self._accounts.get(key), record)
                    if merged_account is not None:
                        self._accounts[key] = merged_account
                    continue
                if not storage_key.startswith("usage.agent."):
                    continue
                product = record.get("product")
                if not isinstance(product, str):
                    continue
                host_id = record.get("host_id")
                key = (scope[0], owner, host_id, product)
                self._display[key] = self._merge_hydrated_record(
                    self._display.get(key),
                    record,
                    (
                        "snapshot",
                        "read_at",
                        "reserve_read_at",
                        "fresh_until",
                        "pinned_window",
                        "reset_marks",
                    ),
                )
                if dirty_key in self._dirty:
                    self._dirty[dirty_key] = self._display[key]
            slots = {
                (key[2], key[3])
                for key, record in self._display.items()
                if key[:2] == scope and isinstance(record.get("routing_snapshot"), dict)
            }
            slots.update(
                (_windows_host_id(record), record["product"])
                for key, record in self._accounts.items()
                if key[:2] == scope and isinstance(record.get("product"), str)
            )
            for host_id, product in slots:
                self._rebuild_projection(scope[0], owner, host_id, product)
            self._hydrated.add(scope)
        return True

    @staticmethod
    def _window_signature(record: dict[str, Any]) -> str:
        report = record.get("report")
        snapshot = record.get("snapshot")
        windows = (
            {
                "windows": report.get("windows"),
                "account_group": report.get("account_group"),
                "route": report.get("route"),
            }
            if isinstance(report, dict)
            else snapshot.get("windows", snapshot.get("limits"))
            if isinstance(snapshot, dict)
            else None
        )
        return json.dumps(windows, sort_keys=True, separators=(",", ":"), default=str)

    def flush(self, *, now: float | None = None, force: bool = False) -> int:
        """Write due dirty rows; a failure stays dirty and never reaches the status path."""
        with self._account_write_lock:
            return self._flush(now=now, force=force)

    def _flush(self, *, now: float | None, force: bool) -> int:
        if self.snapshot_store is None:
            return 0
        now = time.time() if now is None else now
        with self._lock:
            pending = list(self._dirty.items())
        written = 0
        for (workspace, owner, storage_key), record in pending:
            dirty_key = (workspace, owner, storage_key)
            signature = "" if record is _DELETE else self._window_signature(record)
            if (
                not force
                and record is not _DELETE
                and dirty_key in self._last_written
                and signature == self._persisted_windows.get(dirty_key)
                and now - self._last_written[dirty_key] < 300
            ):
                continue
            try:
                with workspace_scope(workspace):
                    if record is _DELETE:
                        self.snapshot_store.delete(owner, storage_key)
                    elif storage_key.startswith("usage.account."):
                        stored = self._persist_account_merged(
                            owner, storage_key, cast("dict[str, Any]", record)
                        )
                        if stored != record:
                            aid = stored.get("account_id") or storage_key.removeprefix(
                                "usage.account."
                            )
                            with self._lock:
                                self._accounts[(workspace, owner, aid)] = stored
                    else:
                        self.snapshot_store.write(
                            owner, storage_key, cast("dict[str, Any]", record)
                        )
            except Exception:
                _logger.warning("Could not persist usage reading %s", storage_key, exc_info=True)
                continue
            with self._lock:
                self._persisted_windows[dirty_key] = signature
                self._last_written[dirty_key] = now
                if self._dirty.get(dirty_key) is record:
                    self._dirty.pop(dirty_key, None)
                    if record is _DELETE:
                        self._persisted_windows.pop(dirty_key, None)
                        self._last_written.pop(dirty_key, None)
            written += 1
        return written

    def context_line(self, context: QuotaContext) -> str:
        now = time.time()
        (
            tiers,
            quotas,
            storage_available,
            collab,
            groups,
            accounts,
            raw_native_codex,
            raw_native_codex_ts,
        ) = self._evaluate_scoped(context, now=now)
        choice = collab.session_choice
        if not choice.codex_route_pools:
            base_line = quota_line(quotas, tiers, now=now) or ""
        else:
            line_quotas = {k: v for k, v in quotas.items() if k != "codex"}
            default_pool, catalog = self._codex_route_pools_info(
                context,
                choice,
                tiers,
                collab,
                groups,
                now,
                accounts=accounts,
                storage_available=storage_available,
                raw_native_codex=raw_native_codex,
                raw_native_codex_ts=raw_native_codex_ts,
            )
            if context.product == "codex":
                active_pool = self._resolve_session_codex_pool(
                    context, choice, groups, default_pool
                )
                label = f"codex ({active_pool})" if active_pool else "codex"
                if "codex" in quotas:
                    line_quotas[label] = quotas["codex"]
            else:
                any_codex_source = any(has_source for _, (_, _, has_source) in catalog.items())
                if any_codex_source:
                    for pool_id, (pool_quota, _, _) in catalog.items():
                        line_quotas[f"codex ({pool_id})"] = pool_quota
            base_line = quota_line(line_quotas, tiers, now=now) or ""
        if not context.host_id:
            return base_line
        group_tags: list[str] = []
        scoped_readings = self.pool_readings(
            QuotaContext(context.owner_id, context.host_id), now=now, record_evidence=False
        )
        for view in scoped_readings.values():
            if view.group is not None and view.freshness in {"fresh", "old"}:
                pick = view.group.pick or "-"
                group_tags.append(f"[{view.id}: {pick} {view.group.usable}/{view.group.total}]")
        if not group_tags:
            return base_line
        tag_text = " ".join(group_tags)
        return f"{base_line} {tag_text}" if base_line else tag_text

    def context_session_choice_line(self, context: QuotaContext) -> str:
        from omnigent.server.session_choice import active_on, generated_line

        try:
            collab = read_collab_settings(self.preferences, context.owner_id)
            if collab.session_choice_error is not None:
                return "Session choice configuration unavailable."
            settings = collab.session_choice
            if context.host_id is None and settings.schema_version == 2 and settings.enabled:
                return "Scoped limits unavailable: host identity unresolved."
            if not active_on(settings, context.host_id or ""):
                return ""
            return generated_line(settings)
        except Exception:
            _logger.warning(
                "Session choice instructions unavailable for host %s",
                context.host_id,
                exc_info=True,
            )
            return ""

    def session_choice_line(self, conversation: Conversation) -> str:
        from omnigent.runner.routing import routing_host_id
        from omnigent.server.session_choice import active_on, generated_line

        try:
            context = self.context(conversation)
            collab = read_collab_settings(self.preferences, context.owner_id)
            if collab.session_choice_error is not None:
                return "Session choice configuration unavailable."
            settings = collab.session_choice
            host = routing_host_id(conversation, self.conversations)
            context = replace(context, host_id=host)
            if host is None and settings.schema_version == 2 and settings.enabled:
                return "Scoped limits unavailable: host identity unresolved."
            if not active_on(settings, context.host_id or ""):
                return ""
            return generated_line(settings)
        except Exception:
            _logger.warning(
                "Session choice instructions unavailable for %s", conversation.id, exc_info=True
            )
            return ""

    def line(self, conversation: Conversation, owner_hint: str | None = None) -> str:
        """An advisory-source failure must leave the user's instruction text intact."""
        try:
            return self.context_line(self.context(conversation, owner_hint))
        except Exception:
            _logger.warning("Quota snapshot unavailable for %s", conversation.id, exc_info=True)
            return ""

    @staticmethod
    def _is_completion_route_binding(account_id: str, record: dict[str, Any]) -> bool:
        """Recognize reserved fixed-route declarations so they never count as quota pools."""
        if not account_id.startswith(("codex-route-", "codex-rt-")):
            return False
        destination = re.fullmatch(r"codex-route-[a-z][a-z0-9]*-([a-z0-9][a-z0-9_-]*)", account_id)
        if not destination and not re.fullmatch(
            r"codex-rt-[a-z][a-z0-9-]{0,11}-[0-9a-f]{8}", account_id
        ):
            return False
        report = record.get("report") or {}
        host = report.get("host_id")
        if (
            not host
            or report.get("schema_version") != 2
            or any(report.get(k) for k in ("windows", "balances", "activity", "product", "models"))
            or record.get("has_activity")
            or record.get("activity_writer")
            or record.get("last_windows")
            or any(
                report.get(k) for k in ("plan", "renews_at", "details_url", "band", "source_type")
            )
            or _record_parent_account_id(record)
        ):
            return False
        sections = record.get("sections") or {}
        route_section = sections.get("route") or {}
        group_section = sections.get("account_group") or {}
        if route_section.get("cleared") and group_section.get("cleared"):
            return (
                route_section.get("observed_at")
                == group_section.get("observed_at")
                == report.get("observed_at")
            )
        group = _has_active_account_group(record)
        route = report.get("route") or {}
        prefixes = route.get("model_prefixes") or []
        return (
            group is not None
            and group.bucket is None
            and group.hosts == [host]
            and group.scope is not None
            and group.scope.mode == "exclusive"
            and group.scope.host_id == host
            and len(group.members) == 1
            and group.members[0].account_id is not None
            and not group.members[0].windows
            and not route_section.get("cleared")
            and route.get("product") == "codex"
            and route.get("launcher") is False
            and route.get("host_id") == host
            and route.get("host_ids") == [host]
            and len(prefixes) == 1
            and (destination is None or prefixes[0] == destination.group(1))
            and prefixes[0] not in {"cxrouter", "unresolved"}
            and not any(route.get(k) for k in ("models", "endpoint", "limit_codes"))
        )

    @staticmethod
    def _expected_completion_model(context: QuotaContext, clean_model: str | None) -> str | None:
        from omnigent.models.model_override import canonical_model_spelling

        raw = context.model_override or context.reported_model or context.model or clean_model
        if not isinstance(raw, str) or not raw.strip():
            return None
        bare = raw.strip().split("/", 1)[-1].strip()
        if not bare:
            return None
        return canonical_model_spelling(bare)

    def _completion_window_limits(
        self,
        account_id: str,
        pool_id: str,
        record: dict[str, Any],
        *,
        accounts: Sequence[tuple[str, dict[str, Any]]],
        host_id: str,
        canonical_model: str,
        scope_label: str,
        settings: CollabSettings,
        model_groups: Mapping[str, frozenset[str]],
        now: float,
    ) -> dict[str, Any] | None:
        from omnigent.usage.account_groups import model_matches

        model_key = canonical_model.lower()

        def applicable(kind: str, models: list[str] | None) -> bool:
            if not models:
                return kind != "weekly_model"
            return any(model_matches(model_key, prefix) for prefix in models)

        def strict_fresh_until(value: Any) -> float | None:
            parsed = _finite_number(value)
            if parsed is None or parsed <= now:
                return None
            return parsed

        seen: set[str] = set()
        current_id = account_id
        current_rec = record
        account_windows: list[UsageWindow] = []
        readings: dict[str, Any] = {}
        read_at: Any = None
        record_fresh_until: float | None = None
        chain_fresh_until: float | None = None
        while (group := _has_active_account_group(current_rec)) is not None:
            sections = current_rec.get("sections") or {}
            section = sections.get("account_group") or {}
            win_section = sections.get("windows") or {}
            unavailable_at = _finite_number(current_rec.get("last_unavailable_at")) or 0.0
            section_fresh_until = strict_fresh_until(section.get("fresh_until"))
            if (
                current_id in seen
                or current_rec.get("last_attempt_status") == "unavailable"
                or section_fresh_until is None
                or (_section_evidence_at(section, 0) or 0) <= unavailable_at
            ):
                return None
            chain_fresh_until = (
                section_fresh_until
                if chain_fresh_until is None
                else min(chain_fresh_until, section_fresh_until)
            )
            seen.add(current_id)
            pick = group.host_picks.get(host_id)
            if pick is None:
                # Krill reports a shared, measured card total in the same observation
                # as the group. Its global pick never identifies a session's member.
                readings = _active_window_readings(current_rec)
                total = readings.get("card") or {}
                read_at = section.get("observed_at")
                if (
                    current_rec is not record
                    or account_id != "krill"
                    or pool_id != account_id
                    or current_rec.get("source") != "krill"
                    or section.get("source") != "krill"
                    or section.get("explicit_source") != "krill"
                    or win_section.get("source") != "krill"
                    or section.get("host_id")
                    or group.hosts
                    or group.host_picks
                    or current_rec.get("host_id")
                    or _windows_host_id(current_rec)
                    or read_at != current_rec.get("read_at")
                    or read_at != total.get("captured_at")
                    or win_section.get("with_group_at") != read_at
                    or section.get("with_windows_at") != read_at
                    or self._freshness(current_rec, now) != "fresh"
                    or not _window_reading_fresh(total, now)
                ):
                    return None
                try:
                    card = UsageWindow.model_validate(total.get("window"))
                except ValidationError:
                    return None
                if (
                    card.id != "card"
                    or not card.unit
                    or not card.limit_value
                    or card.used_value is None
                    or card.resets_at is None
                    or not applicable(card.kind, card.models)
                ):
                    return None
                account_windows = [card]
                record_fresh_until = chain_fresh_until
                break
            member = next((item for item in group.members if item.member_id == pick), None)
            if member is None:
                return None
            if member.inline_id is not None:
                account_windows = list(member.windows)
                read_at = section.get("observed_at")
                record_fresh_until = chain_fresh_until
                readings = {}
                break
            leaf = next((item for aid, item in accounts if aid == member.member_id), None)
            if leaf is None:
                return None
            scope = resolve_pool_scope(
                member.member_id, settings, record=leaf, model_groups=model_groups
            )
            if not _account_visible_for_host(leaf, host_id, scope)[0]:
                return None
            current_id = member.member_id
            current_rec = leaf
        else:
            leaf_fresh_until = strict_fresh_until(current_rec.get("fresh_until"))
            if (
                self._freshness(current_rec, now) != "fresh"
                or leaf_fresh_until is None
                or current_rec.get("last_attempt_status") == "unavailable"
            ):
                return None
            record_fresh_until = (
                leaf_fresh_until
                if chain_fresh_until is None
                else min(chain_fresh_until, leaf_fresh_until)
            )
            read_at = current_rec.get("read_at")
            read_at_num = _finite_number(read_at)
            if read_at_num is None or read_at_num <= (
                _finite_number(current_rec.get("last_unavailable_at")) or 0.0
            ):
                return None
            raw = current_rec.get("report")
            if raw is None:
                return None
            try:
                report = parse_usage_report(raw)
            except ValidationError:
                return None
            readings = current_rec.get("window_readings") or {}
            # Project only windows owned by this exact matched registration.
            account_windows = [
                w for w in _account_windows(current_rec, report) if applicable(w.kind, w.models)
            ]

        read_at_num = _finite_number(read_at)
        if read_at_num is None or read_at_num <= 0 or record_fresh_until is None:
            return None
        windows: list[dict[str, Any]] = []
        used_labels: set[str] = set()
        included_reads: list[float] = []
        for window in account_windows:
            if len(windows) >= 8:
                break
            if not applicable(window.kind, window.models):
                continue
            measured = readings.get(window.id)
            window_fresh_until = record_fresh_until
            if measured is not None:
                if not _window_reading_fresh(measured, now):
                    continue
                measured_fresh = (
                    strict_fresh_until(measured.get("fresh_until"))
                    if "fresh_until" in measured
                    else record_fresh_until
                )
                if measured_fresh is None:
                    continue
                window_fresh_until = min(window_fresh_until, measured_fresh)
            if seen and window.window_minutes is None and window.kind in _KIND_MINUTES:
                window = window.model_copy(update={"window_minutes": _KIND_MINUTES[window.kind]})
            resets_num = _finite_number(window.resets_at)
            if window.resets_at is not None and (resets_num is None or resets_num <= now):
                continue
            pct = _finite_number(window.percent_used)
            used_val = _finite_number(window.used_value)
            limit_val = _finite_number(window.limit_value)
            if pct is not None:
                used_percent = pct
            elif used_val is not None and limit_val is not None and limit_val > 0:
                used_percent = min(100.0, max(0.0, used_val / limit_val * 100.0))
            else:
                continue
            label, aria_label = self._provider_window_labels(window)
            if label in used_labels:
                fallback = window.id.strip()[:16]
                if not fallback or fallback in used_labels:
                    continue
                label = fallback
                aria_label = (window.label or window.id).strip()[:64] or label
            if not label or not aria_label:
                continue
            used_labels.add(label)
            entry: dict[str, Any] = {
                "label": label,
                "aria_label": aria_label,
                "used_percent": used_percent,
                "fresh_until": (
                    int(window_fresh_until)
                    if float(window_fresh_until).is_integer()
                    else window_fresh_until
                ),
            }
            if type(window.window_minutes) is int and window.window_minutes > 0:
                entry["duration_mins"] = window.window_minutes
            if resets_num is not None and resets_num > 0:
                entry["resets_at"] = (
                    int(resets_num) if float(resets_num).is_integer() else resets_num
                )
            windows.append(entry)
            cap_val = measured.get("captured_at") if isinstance(measured, dict) else read_at
            cap_num = _finite_number(cap_val)
            included_reads.append(cap_num if cap_num is not None else read_at_num)
        if not windows:
            return None
        return {
            "provider": "Codex",
            "scope": scope_label,
            "pool": pool_id[:64],
            "captured_at": int(max(included_reads)),
            "windows": windows,
        }

    def _codex_completion_limits(
        self,
        *,
        context: QuotaContext,
        owner_id: str,
        host_id: str,
        resolved_host_id: str | None,
        conversation: Conversation,
        clean_model: str | None,
        completion_observations: CompletionObservationIndex,
        expected_host: str | None,
        now: float,
    ) -> dict[str, Any]:
        """Resolve native Codex footer limits strictly from ``collab.cx-completion/1``."""
        from omnigent.models.model_reference import canonical_pool

        empty: dict[str, Any] = {
            "rate_limits": None,
            "provider_usage_limits": None,
            "pool": None,
            "session_provider": None,
        }
        # Only codex-native binds Conversation.external_session_id to the relay thread.
        if (
            context.harness != "codex-native"
            or resolved_host_id != host_id
            or context.owner_id != owner_id
            or (
                completion_observations.owner is not None
                and completion_observations.owner != owner_id
            )
            or time.monotonic() - completion_observations.received >= HARNESS_ADMISSION_MAX_AGE_S
        ):
            return empty
        expected_model = self._expected_completion_model(context, clean_model)
        row: CompletionObservationRow | None
        row, _reason = completion_observations.lookup(
            conversation.external_session_id,
            now=now,
            expected_host=expected_host,
            expected_canonical_model=expected_model,
        )
        if row is None:
            return empty
        session_provider = row.provider_id if completion_observations.multiple else None
        base: dict[str, Any] = {
            **empty,
            "session_provider": session_provider,
            "route_expires_at": row.expires_at,
        }
        (
            storage_available,
            settings,
            model_groups,
            _tiers,
            _candidates,
            accounts,
            _native_codex,
        ) = self._snapshot_quota_inputs(context, all_hosts=False)
        if not storage_available or row.pool_id is None or row.canonical_model is None:
            return base
        active_pool = canonical_pool(row.pool_id, model_groups)
        mapped = settings.session_choice.codex_route_pools.get(row.provider_id)
        if mapped is not None and canonical_pool(mapped, model_groups) != active_pool:
            return base
        matching: list[tuple[str, dict[str, Any]]] = []
        for account_id, record in accounts:
            if (
                self._is_completion_route_binding(account_id, record)
                or _record_is_archived(record)
                or canonical_pool(account_id, model_groups) != active_pool
            ):
                continue
            if _silent_account(record, now) and _has_active_account_group(record) is None:
                continue
            scope = resolve_pool_scope(
                account_id, settings, record=record, model_groups=model_groups
            )
            if _account_visible_for_host(record, host_id, scope)[0]:
                matching.append((account_id, record))
        # Fail closed when zero or multiple Usage Board registrations match this pool.
        if len(matching) != 1:
            return base
        matched_id, matched_record = matching[0]
        reported_limits = self._completion_window_limits(
            matched_id,
            active_pool,
            matched_record,
            accounts=accounts,
            host_id=host_id,
            canonical_model=row.canonical_model,
            scope_label=session_provider or "Codex",
            settings=settings,
            model_groups=model_groups,
            now=now,
        )
        if reported_limits is None:
            return base
        return {
            "rate_limits": None,
            "provider_usage_limits": reported_limits,
            "pool": active_pool,
            "session_provider": session_provider,
            "route_expires_at": row.expires_at,
        }
