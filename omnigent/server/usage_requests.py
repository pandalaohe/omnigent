"""Server-proxied per-request usage reads scoped to the authenticated owner."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from omnigent.server.agent_quota import AgentQuotaService
from omnigent.server.server_config import UsageRequestSource
from omnigent.stores.usage_hours_store import _activity_cutoff_hour, hours_of
from omnigent.stores.usage_requests_store import (
    MAX_HOUR_SECTIONS_JSON_BYTES,
    RequestRowRecord,
    UsageRequestsStore,
    encode_hour_sections,
    parse_at_us,
)
from omnigent.usage.contract import (
    UsageRequestIngestResult,
    UsageRequestRejectedItem,
    UsageRequestRow,
    UsageRequestSection,
    UsageRequestsError,
    UsageRequestsView,
    UsageRequestTokens,
)

_logger = logging.getLogger(__name__)

REQUEST_SOURCE_TIMEOUT_S = 5.0
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_ALLOWED_QUERY_KEYS = frozenset(
    {"hour", "tz", "account", "model", "host", "agent", "cursor", "limit"}
)
_UPSTREAM_422_ERRORS = frozenset({"invalid-cursor", "cursor-scope-mismatch", "invalid-query"})
_STATUS_VALUES = frozenset({"ok", "error", "cancelled"})
_ACCOUNT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_TOKEN_FIELDS = ("input", "cache_read", "cache_write", "output", "reasoning")
_OPTIONAL_STRING_FIELDS = (
    "host",
    "agent",
    "group",
    "model",
    "model_requested",
    "cost_basis",
    "error_class",
)


def _has_control(value: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


@dataclass(frozen=True)
class UsageRequestsFilter:
    hour: int
    tz: str = "UTC"
    account: tuple[str, ...] = ()
    model: tuple[str, ...] = ()
    host: tuple[str, ...] = ()
    agent: tuple[str, ...] = ()
    cursor: str | None = None
    limit: int = 8

    @classmethod
    def parse(cls, query: Any, now: float) -> UsageRequestsFilter:
        if set(query.keys()) - _ALLOWED_QUERY_KEYS:
            raise ValueError("Invalid usage request query")

        def one(name: str, default: str | None = None) -> str | None:
            values = query.getlist(name)
            if len(values) > 1:
                raise ValueError(f"Duplicate {name} parameter")
            return values[0] if values else default

        raw_hour = one("hour")
        if raw_hour is None or re.fullmatch(r"-?[0-9]{1,16}", raw_hour) is None:
            raise ValueError("hour must be a UTC hour start in Unix seconds")
        hour = int(raw_hour)
        current_hour = hours_of(int(now))
        cutoff_hour = _activity_cutoff_hour(int(now))
        if hour % 3600 != 0 or hour > current_hour or hour < cutoff_hour:
            raise ValueError("hour is out of range")

        tz = one("tz", "UTC")
        assert tz is not None
        ZoneInfo(tz)

        raw_limit = one("limit", "8")
        if raw_limit is None or re.fullmatch(r"[0-9]{1,2}", raw_limit) is None:
            raise ValueError("limit must be an integer from 1 to 50")
        limit = int(raw_limit)
        if not 1 <= limit <= 50:
            raise ValueError("limit must be an integer from 1 to 50")

        cursor = one("cursor")
        if cursor is not None and (
            not cursor
            or len(cursor.encode("utf-8")) > 512
            or re.fullmatch(r"[\x21-\x7e]+", cursor) is None
        ):
            raise ValueError("Invalid cursor")

        selected: dict[str, tuple[str, ...]] = {}
        for name, max_length in (("account", 64), ("model", 128), ("host", 64), ("agent", 32)):
            values = query.getlist(name)
            if len(values) > 64:
                raise ValueError(f"Too many {name} values")
            for value in values:
                if len(value) > max_length or _has_control(value):
                    raise ValueError(f"Invalid {name} value")
                if name == "account" and not value:
                    raise ValueError("Invalid account value")
                if (
                    name == "agent"
                    and value
                    and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,31}", value) is None
                ):
                    raise ValueError("Invalid agent value")
            selected[name] = tuple(sorted(set(values)))

        return cls(
            hour=hour,
            tz=tz,
            account=selected["account"],
            model=selected["model"],
            host=selected["host"],
            agent=selected["agent"],
            cursor=cursor,
            limit=limit,
        )


def resolve_owner_accounts(
    service: AgentQuotaService,
    owner: str,
    requested: tuple[str, ...],
    bound_ids: frozenset[str],
    now: float,
) -> tuple[str, ...]:
    """Resolve the caller's allowed upstream account scope from server state."""
    overview = service.overview(owner, now=now, include_marks=False)
    relations = service.pool_store.read_map(owner) if service.pool_store is not None else {}
    non_usage = {account_id for account_id, rel in relations.items() if rel.channel != "usage"}
    tile_ids = {account.id for account in overview.accounts}
    gateway_ids = bound_ids.intersection(
        account.id
        for account in overview.accounts
        if account.kind != "native" and account.id not in non_usage
    )
    owned_ids = tile_ids | set(relations)

    if requested:
        if any(account_id not in owned_ids for account_id in requested):
            raise UsageRequestsError(403, "Usage account is outside your scope")
        resolved: set[str] = set()
        for account_id in requested:
            if account_id in gateway_ids:
                resolved.add(account_id)
            for child_id, relation in relations.items():
                if (
                    relation.channel == "usage"
                    and relation.parent_account_id == account_id
                    and child_id in gateway_ids
                ):
                    resolved.add(child_id)
        return tuple(sorted(resolved))
    return tuple(sorted(gateway_ids))


def _printable_str(value: Any, *, min_len: int, max_len: int) -> str | None:
    if (
        not isinstance(value, str)
        or not (min_len <= len(value) <= max_len)
        or not value.isprintable()
        or _has_control(value)
    ):
        return None
    return value


def _validate_optional_str(value: Any, *, max_len: int = 256) -> tuple[bool, str | None]:
    if value is None:
        return True, None
    checked = _printable_str(value, min_len=0, max_len=max_len)
    if checked is None:
        return False, None
    return True, checked or None


def _validate_nonneg_number(value: Any) -> tuple[bool, float | None]:
    if value is None:
        return True, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False, None
    try:
        out = float(value)
    except OverflowError:
        return False, None
    if not math.isfinite(out) or out < 0:
        return False, None
    return True, out


def _validate_cost_usd(value: Any) -> tuple[bool, str | None]:
    if value is None:
        return True, None
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 64
        or value != value.strip()
        or value.startswith("+")
        or _has_control(value)
    ):
        return False, None
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return False, None
    if not amount.is_finite() or amount < 0:
        return False, None
    return True, "0" if amount.is_zero() else value


def _validate_tokens(value: Any) -> tuple[bool, dict[str, int | None]]:
    empty: dict[str, int | None] = dict.fromkeys(_TOKEN_FIELDS)
    if value is None:
        return True, empty
    if not isinstance(value, Mapping):
        return False, empty
    parsed: dict[str, int | None] = {}
    for name in _TOKEN_FIELDS:
        raw_item = value.get(name)
        if raw_item is None:
            parsed[name] = None
        elif type(raw_item) is int and 0 <= raw_item <= 2**63 - 1:
            parsed[name] = raw_item
        else:
            return False, empty
    return True, parsed


def _validate_row(
    raw: Mapping[str, Any], *, now: float, retention_days: int
) -> tuple[RequestRowRecord | None, str | None]:
    row_id = _printable_str(raw.get("id"), min_len=1, max_len=128)
    if row_id is None:
        return None, "invalid_id"

    account = raw.get("account")
    if not isinstance(account, str) or _ACCOUNT_PATTERN.fullmatch(account) is None:
        return None, "invalid_account"

    raw_at = raw.get("at")
    if not isinstance(raw_at, str) or _has_control(raw_at):
        return None, "invalid_at"
    try:
        at_us = parse_at_us(raw_at)
    except (ValueError, OverflowError):
        return None, "invalid_at"

    max_future_us = int((now + 300.0) * 1_000_000)
    min_retained_us = int((now - retention_days * 86400) * 1_000_000)
    if at_us > max_future_us:
        return None, "future_at"
    if at_us < min_retained_us:
        return None, "expired_at"

    source = _printable_str(raw.get("source"), min_len=1, max_len=64)
    if source is None:
        return None, "invalid_field:source"

    status = raw.get("status")
    if not isinstance(status, str) or status not in _STATUS_VALUES:
        return None, "invalid_field:status"

    opt_strings: dict[str, str | None] = {}
    for field_name in _OPTIONAL_STRING_FIELDS:
        ok, checked = _validate_optional_str(raw.get(field_name))
        if not ok:
            return None, f"invalid_field:{field_name}"
        opt_strings[field_name] = checked

    tok_ok, tokens = _validate_tokens(raw.get("tokens"))
    if not tok_ok:
        return None, "invalid_field:tokens"

    cost_ok, cost_usd = _validate_cost_usd(raw.get("cost_usd"))
    if not cost_ok:
        return None, "invalid_field:cost_usd"

    ttft_ok, ttft_ms = _validate_nonneg_number(raw.get("ttft_ms"))
    if not ttft_ok:
        return None, "invalid_field:ttft_ms"

    dur_ok, duration_ms = _validate_nonneg_number(raw.get("duration_ms"))
    if not dur_ok:
        return None, "invalid_field:duration_ms"

    tps_ok, tps = _validate_nonneg_number(raw.get("tps"))
    if not tps_ok:
        return None, "invalid_field:tps"

    raw_http = raw.get("http_status")
    if raw_http is not None and not (type(raw_http) is int and 0 <= raw_http <= 2**31 - 1):
        return None, "invalid_field:http_status"

    raw_fallback = raw.get("fallback")
    if raw_fallback is not None and type(raw_fallback) is not bool:
        return None, "invalid_field:fallback"

    return (
        RequestRowRecord(
            id=row_id,
            source=source,
            account=account,
            at_us=at_us,
            host=opt_strings["host"],
            agent=opt_strings["agent"],
            group=opt_strings["group"],
            model=opt_strings["model"],
            model_requested=opt_strings["model_requested"],
            tokens_input=tokens["input"],
            tokens_cache_read=tokens["cache_read"],
            tokens_cache_write=tokens["cache_write"],
            tokens_output=tokens["output"],
            tokens_reasoning=tokens["reasoning"],
            cost_usd=cost_usd,
            cost_basis=opt_strings["cost_basis"],
            ttft_ms=ttft_ms,
            duration_ms=duration_ms,
            tps=tps,
            status=status,
            http_status=raw_http,
            error_class=opt_strings["error_class"],
            fallback=raw_fallback,
        ),
        None,
    )


def _parse_hour_statuses(
    raw_hours: Any, *, now: float, min_hour: int, max_rows: int
) -> list[tuple[str, int, dict[str, UsageRequestSection]]]:
    if raw_hours is None:
        return []
    if not isinstance(raw_hours, list):
        raise UsageRequestsError(422, "hours must be a list")
    if len(raw_hours) > max_rows:
        raise UsageRequestsError(413, f"At most {max_rows} hour entries allowed per batch")
    max_hour = hours_of(int(now + 300.0))
    parsed: list[tuple[str, int, dict[str, UsageRequestSection]]] = []
    for entry in raw_hours:
        if not isinstance(entry, Mapping):
            raise UsageRequestsError(422, "Invalid hour status entry")
        account = entry.get("account")
        hour = entry.get("hour")
        raw_sections = entry.get("sections")
        if (
            not isinstance(account, str)
            or _ACCOUNT_PATTERN.fullmatch(account) is None
            or type(hour) is not int
            or hour < 0
            or hour % 3600 != 0
            or hour > max_hour
            or not isinstance(raw_sections, Mapping)
            or len(raw_sections) > 32
        ):
            raise UsageRequestsError(422, "Invalid hour status entry")
        if hour < min_hour:
            continue
        sections: dict[str, UsageRequestSection] = {}
        for name, item in raw_sections.items():
            clean_name = _printable_str(name, min_len=1, max_len=64)
            if clean_name is None or not isinstance(item, Mapping):
                raise UsageRequestsError(422, "Invalid hour status section")
            state = _printable_str(item.get("state"), min_len=1, max_len=32)
            reason_ok, reason = _validate_optional_str(item.get("reason"), max_len=256)
            if state is None or not reason_ok:
                raise UsageRequestsError(422, "Invalid hour status section")
            sections[clean_name] = UsageRequestSection(state=state, reason=reason)
        if len(encode_hour_sections(sections).encode("utf-8")) > MAX_HOUR_SECTIONS_JSON_BYTES:
            raise UsageRequestsError(422, "Hour status sections exceed size limit")
        parsed.append((account, hour, sections))
    return parsed


def ingest_usage_requests(
    store: UsageRequestsStore,
    owner: str,
    payload: Any,
    *,
    now: float,
    retention_days: int,
    max_rows: int,
) -> UsageRequestIngestResult:
    """Validate and persist one push batch of per-request usage rows and hour status."""
    if not isinstance(payload, Mapping) or "rows" not in payload:
        raise UsageRequestsError(422, "Envelope must be a JSON object with a rows list")
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        raise UsageRequestsError(422, "Envelope requires a rows list")
    if len(raw_rows) > max_rows:
        raise UsageRequestsError(413, f"At most {max_rows} rows allowed per batch")
    for item in raw_rows:
        if not isinstance(item, Mapping):
            raise UsageRequestsError(422, "Each row entry must be a JSON object")

    min_hour = hours_of(int(now)) - retention_days * 86400
    hours = _parse_hour_statuses(
        payload.get("hours"), now=now, min_hour=min_hour, max_rows=max_rows
    )
    valid_rows: list[RequestRowRecord] = []
    rejected: list[UsageRequestRejectedItem] = []
    expired_rows = 0
    for index, raw_row in enumerate(raw_rows):
        record, err_code = _validate_row(raw_row, now=now, retention_days=retention_days)
        if err_code == "expired_at":
            expired_rows += 1
        elif err_code is not None or record is None:
            rejected.append(UsageRequestRejectedItem(index=index, code=err_code or "invalid"))
        else:
            valid_rows.append(record)

    counts = store.ingest(owner, valid_rows, hours, now=now)
    return UsageRequestIngestResult(
        accepted=counts["accepted"],
        updated=counts["updated"],
        unchanged=counts["unchanged"] + expired_rows,
        hours=counts["hours"],
        rejected=rejected,
    )


def _resolve_local_accounts(
    service: AgentQuotaService,
    requests_store: UsageRequestsStore,
    owner: str,
    requested: tuple[str, ...],
    now: float,
) -> tuple[str, ...]:
    overview = service.overview(owner, now=now, include_marks=False)
    relations = service.pool_store.read_map(owner) if service.pool_store is not None else {}
    pushed_accounts = requests_store.known_accounts(owner)
    non_usage = {account_id for account_id, rel in relations.items() if rel.channel != "usage"}
    usage_tile_ids = {
        account.id
        for account in overview.accounts
        if account.kind != "native" and account.id not in non_usage
    }
    owned_ids = {account.id for account in overview.accounts} | set(relations) | pushed_accounts
    local_candidates = usage_tile_ids | {acct for acct in pushed_accounts if acct not in non_usage}

    if requested:
        if any(account_id not in owned_ids for account_id in requested):
            raise UsageRequestsError(403, "Usage account is outside your scope")
        resolved: set[str] = set()
        for account_id in requested:
            if account_id in local_candidates:
                resolved.add(account_id)
            for child_id, relation in relations.items():
                if (
                    relation.channel == "usage"
                    and relation.parent_account_id == account_id
                    and child_id in local_candidates
                ):
                    resolved.add(child_id)
        return tuple(sorted(resolved))
    return tuple(sorted(local_candidates))


def _is_local_cursor(cursor: str) -> bool:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return False
    return isinstance(payload, Mapping) and payload.get("v") == 2


def _resolve_auth_header(source: UsageRequestSource) -> dict[str, str]:
    if source.credential_env is not None:
        token = os.environ.get(source.credential_env, "")
    elif source.credential_file is not None:
        try:
            token = Path(source.credential_file).read_bytes().decode("utf-8")
        except OSError:
            _logger.warning("usage.request_source credential_file could not be read")
            raise UsageRequestsError(503, "Usage request credential is unavailable") from None
        token = re.sub(r"\r?\n\Z", "", token)
    else:
        return {}
    if not token or re.search(r"[\s\x00-\x1f\x7f-\x9f]", token):
        _logger.warning("usage.request_source credential is unset or invalid")
        raise UsageRequestsError(503, "Usage request credential is unavailable")
    return {"Authorization": f"Bearer {token}"}


def _nonneg_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _optional_str(value: Any, *, max_length: int = 128) -> str | None:
    if not isinstance(value, str) or not value or len(value) > max_length or _has_control(value):
        return None
    return value


def _cost_str(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        raw = repr(value)
    elif isinstance(value, str) and len(value) <= 64:
        raw = value
    else:
        return None
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return None
    return str(amount) if amount.is_finite() else None


def _project_row(raw: Any) -> UsageRequestRow | None:
    if not isinstance(raw, Mapping):
        return None
    row_id = _optional_str(raw.get("id"), max_length=128)
    at = _optional_str(raw.get("at"), max_length=64)
    if row_id is None or at is None:
        return None
    raw_tokens = raw.get("tokens")
    tokens_map = raw_tokens if isinstance(raw_tokens, Mapping) else {}
    tokens = UsageRequestTokens(
        input=_nonneg_int(tokens_map.get("input")),
        cache_read=_nonneg_int(tokens_map.get("cache_read")),
        cache_write=_nonneg_int(tokens_map.get("cache_write")),
        output=_nonneg_int(tokens_map.get("output")),
        reasoning=_nonneg_int(tokens_map.get("reasoning")),
    )
    raw_status = raw.get("status")
    status = raw_status if isinstance(raw_status, str) and raw_status in _STATUS_VALUES else "ok"
    raw_http = raw.get("http_status")
    http_status = raw_http if type(raw_http) is int and 100 <= raw_http <= 599 else None
    raw_tps = raw.get("tps")
    tps = (
        float(raw_tps)
        if isinstance(raw_tps, (int, float)) and not isinstance(raw_tps, bool) and raw_tps >= 0
        else None
    )
    raw_fallback = raw.get("fallback")
    fallback = raw_fallback if isinstance(raw_fallback, bool) else None
    return UsageRequestRow(
        id=row_id,
        source=_optional_str(raw.get("source"), max_length=32),
        at=at,
        host=_optional_str(raw.get("host"), max_length=64),
        agent=_optional_str(raw.get("agent"), max_length=64),
        account=_optional_str(raw.get("account"), max_length=64),
        group=_optional_str(raw.get("group"), max_length=64),
        model=_optional_str(raw.get("model"), max_length=128),
        model_requested=_optional_str(raw.get("model_requested"), max_length=128),
        tokens=tokens,
        cost_usd=_cost_str(raw.get("cost_usd")),
        cost_basis=_optional_str(raw.get("cost_basis"), max_length=32),
        ttft_ms=_nonneg_int(raw.get("ttft_ms")),
        duration_ms=_nonneg_int(raw.get("duration_ms")),
        tps=tps,
        status=status,
        http_status=http_status,
        error_class=_optional_str(raw.get("error_class"), max_length=32),
        fallback=fallback,
    )


def _project_sections(raw: Any) -> dict[str, UsageRequestSection] | None:
    if not isinstance(raw, Mapping):
        return None
    projected: dict[str, UsageRequestSection] = {}
    for key in ("litellm", "relay"):
        entry = raw.get(key)
        if isinstance(entry, Mapping):
            state = _optional_str(entry.get("state"), max_length=32)
            if state is not None:
                projected[key] = UsageRequestSection(
                    state=state,
                    reason=_optional_str(entry.get("reason"), max_length=64),
                )
    return projected or None


def _project_page(payload: Any, filters: UsageRequestsFilter) -> UsageRequestsView:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("rows"), list):
        raise UsageRequestsError(502, "Upstream request source returned an invalid response")
    rows: list[UsageRequestRow] = []
    for item in payload["rows"][: filters.limit]:
        projected = _project_row(item)
        if projected is None:
            raise UsageRequestsError(502, "Upstream request source returned an invalid response")
        rows.append(projected)
    raw_cursor = payload.get("next_cursor")
    next_cursor: str | None = None
    if raw_cursor is not None:
        if (
            not isinstance(raw_cursor, str)
            or not raw_cursor
            or len(raw_cursor.encode("utf-8")) > 512
            or re.fullmatch(r"[\x21-\x7e]+", raw_cursor) is None
        ):
            raise UsageRequestsError(502, "Upstream request source returned an invalid cursor")
        next_cursor = raw_cursor
    raw_retained = payload.get("retained_from")
    retained_from = raw_retained if type(raw_retained) is int else None
    sections = _project_sections(payload.get("sections"))
    section_states = {section.state for section in (sections or {}).values()}
    state: Literal["ok", "expired", "partial"] = "ok"
    if payload.get("state") == "expired" or section_states == {"expired"}:
        state = "expired"
    elif payload.get("state") in ("partial", "unavailable", "over-cap") or section_states & {
        "expired",
        "over-cap",
        "partial",
        "unavailable",
    }:
        state = "partial"
    return UsageRequestsView(
        hour=filters.hour,
        tz=filters.tz,
        state=state,
        rows=rows,
        next_cursor=next_cursor,
        retained_from=retained_from,
        sections=sections,
    )


async def fetch_usage_requests(
    service: AgentQuotaService,
    owner: str,
    query: Any,
    *,
    request_source: UsageRequestSource | None,
    now: float,
    timeout_s: float | None = None,
    requests_store: UsageRequestsStore | None = None,
    requests_retention_days: int = 90,
) -> UsageRequestsView:
    """Validate, scope, read locally or proxy and project one page of per-request usage rows."""
    try:
        filters = UsageRequestsFilter.parse(query, now)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise UsageRequestsError(422, str(exc)) from None

    proxy_configured = (
        request_source is not None
        and owner in request_source.owners
        and bool(request_source.account_ids.get(owner))
    )

    if requests_store is not None:
        retained_from = hours_of(int(now)) - requests_retention_days * 86400
        local_accounts = await asyncio.to_thread(
            _resolve_local_accounts,
            service,
            requests_store,
            owner,
            filters.account,
            now,
        )

        async def _read_local() -> UsageRequestsView:
            return await asyncio.to_thread(
                requests_store.read_page,
                owner,
                hour=filters.hour,
                accounts=local_accounts,
                tz=filters.tz,
                hosts=filters.host,
                agents=filters.agent,
                models=filters.model,
                cursor=filters.cursor,
                limit=filters.limit,
            )

        if filters.hour < retained_from:
            if filters.cursor is not None:
                await _read_local()
            return UsageRequestsView(
                hour=filters.hour,
                tz=filters.tz,
                state="expired",
                rows=[],
                retained_from=retained_from,
            )

        has_local = await asyncio.to_thread(
            requests_store.has_scope_data,
            owner,
            hour=filters.hour,
            accounts=local_accounts,
        )
        if not has_local and proxy_configured and request_source is not None:
            upstream_accounts = await asyncio.to_thread(
                resolve_owner_accounts,
                service,
                owner,
                filters.account,
                request_source.account_ids.get(owner, frozenset()),
                now,
            )
            if upstream_accounts:
                if filters.cursor is not None and _is_local_cursor(filters.cursor):
                    raise UsageRequestsError(422, "cursor-scope-mismatch")
                return await _proxy_usage_requests(
                    filters,
                    request_source=request_source,
                    upstream_accounts=upstream_accounts,
                    timeout_s=timeout_s,
                )

        return await _read_local()

    if request_source is None:
        raise UsageRequestsError(404, "not_configured")
    if owner not in request_source.owners:
        raise UsageRequestsError(403, "Usage request records are unavailable for this owner")

    upstream_accounts = await asyncio.to_thread(
        resolve_owner_accounts,
        service,
        owner,
        filters.account,
        request_source.account_ids.get(owner, frozenset()),
        now,
    )
    if not upstream_accounts:
        raise UsageRequestsError(404, "no_gateway_binding")
    return await _proxy_usage_requests(
        filters,
        request_source=request_source,
        upstream_accounts=upstream_accounts,
        timeout_s=timeout_s,
    )


async def _proxy_usage_requests(
    filters: UsageRequestsFilter,
    *,
    request_source: UsageRequestSource,
    upstream_accounts: tuple[str, ...],
    timeout_s: float | None = None,
) -> UsageRequestsView:
    effective_timeout = REQUEST_SOURCE_TIMEOUT_S if timeout_s is None else timeout_s

    headers = {"Accept": "application/json", **_resolve_auth_header(request_source)}
    params: list[tuple[str, str | int | float | bool | None]] = [
        ("hour", str(filters.hour)),
        ("limit", str(filters.limit)),
    ]
    for account_id in upstream_accounts:
        params.append(("account", account_id))
    for host in filters.host:
        params.append(("host", host))
    for agent in filters.agent:
        params.append(("agent", agent))
    for model in filters.model:
        params.append(("model", model))
    if filters.cursor is not None:
        params.append(("cursor", filters.cursor))

    url = f"{request_source.base_url}/api/v2/responses"
    data = bytearray()
    try:
        async with (
            asyncio.timeout(effective_timeout),
            httpx.AsyncClient(
                timeout=effective_timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client,
            client.stream("GET", url, params=params, headers=headers) as response,
        ):
            status_code = response.status_code
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > _MAX_RESPONSE_BYTES:
                    raise UsageRequestsError(502, "Upstream request response exceeded size limit")
                data.extend(chunk)
    except (TimeoutError, httpx.TimeoutException):
        raise UsageRequestsError(504, "request_source_timeout") from None
    except httpx.HTTPError:
        raise UsageRequestsError(502, "Upstream request source could not be reached") from None

    body: Any = None
    if data:
        try:
            body = json.loads(data)
        except ValueError:
            body = None

    if status_code == 200:
        return _project_page(body, filters)
    upstream_error = body.get("error") if isinstance(body, Mapping) else None
    if status_code == 404 and upstream_error == "unknown-account":
        raise UsageRequestsError(404, "no_gateway_binding")
    if status_code == 422:
        code = upstream_error if upstream_error in _UPSTREAM_422_ERRORS else "invalid-query"
        raise UsageRequestsError(422, str(code))
    if status_code == 503:
        raise UsageRequestsError(503, "Upstream request source is unavailable")
    raise UsageRequestsError(502, "Upstream request source returned an unexpected status")
