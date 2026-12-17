"""Complete-window analysis orchestration with an explicit shared scan budget."""

import time
from contextlib import suppress
from dataclasses import replace
from datetime import date, datetime
from fractions import Fraction
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.db_models import current_workspace_id
from omnigent.stores.usage_agent_parts import MEASURES, split_row
from omnigent.stores.usage_hours_store import UsageReadLimit
from omnigent.usage.analysis_filters import AnalysisFilter
from omnigent.usage.analysis_fold import AnalysisFold
from omnigent.usage.analysis_presentation import display_values, model_family
from omnigent.usage.contract import AnalysisSpan, UsagePoolSpendAmount, UsagePoolSpendView
from omnigent.usage.pricing import PricingBaseline
from omnigent.usage.pricing_projection import (
    ValueUsageFold,
    _PricingFold,
    add_card_models,
    value_usage,
)
from omnigent.usage.ranges import RangeKey

_PREWARM_TZ_KEY = "usage_meta.prewarm_tz"
_PREWARM_TZ_PREFIX = "usage_meta."
_DEFAULT_MAX_RECENT_TZS = 3
_BEST_EFFORT_PREWARM_ERRORS = (
    SQLAlchemyError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ZoneInfoNotFoundError,
)
CARD_MODEL_LIMIT = 20000


def _exact(value, currency=None):
    if value.state != "exact" or value.low is None:
        return None
    if currency is not None and value.currency != currency:
        return None
    return Fraction(value.low)


def _percent(part, whole):
    return (
        float(Fraction(part) * 100 / whole) if part is not None and whole and whole > 0 else None
    )


def _comparison(current, previous):
    def change(current, previous):
        ratio = _percent(current, previous)
        return ratio - 100 if ratio is not None else None

    api, paid = current["api_value"], current["paid"]
    tokens, old_tokens = current["tokens"], previous["tokens"]
    new_api, old_api = _exact(api), _exact(previous["api_value"], api.currency)
    new_paid, old_paid = _exact(paid), _exact(previous["paid"], paid.currency)
    same_usage = (
        new_api - tokens * old_api / old_tokens
        if new_api is not None and old_api is not None and old_tokens and tokens is not None
        else None
    )
    return {
        "api_change_pct": change(new_api, old_api),
        "paid_change_pct": change(new_paid, old_paid),
        "tokens_change_pct": change(tokens, old_tokens),
        "payback_change_pct": change(_exact(current["payback"]), _exact(previous["payback"])),
        "same_usage": float(same_usage) if same_usage is not None else None,
        "same_usage_amount": float(abs(same_usage)) if same_usage is not None else None,
        "same_spend_pct": change(Fraction(tokens) / new_paid, Fraction(old_tokens) / old_paid)
        if new_paid and old_paid and old_tokens and tokens is not None
        else None,
    }


def _cumulative(payload, filters):
    currency = payload["totals"]["api_value"].currency
    points = {}
    zone = ZoneInfo(filters.tz)
    for key, window in (("current", payload), ("previous", payload.get("previous"))):
        if window is None or not window["series"]:
            continue
        series = window["series"]
        values = [_exact(point["api_value"], currency) for point in series]
        if any(value is None for value in values):
            continue
        span = window["span"]
        start = datetime.fromtimestamp(span.requested_from, zone).date()
        total = Fraction(0)
        for point, value in zip(series, values, strict=True):
            assert value is not None
            at = point["at"]
            index = (
                (date.fromisoformat(at) - start).days
                if isinstance(at, str)
                else (at - span.counted_from) // 3600
            )
            total += value
            row = points.setdefault(index, {"index": index, "at": at})
            row[key] = float(total)
            if key == "current":
                row["bucket"] = float(value)
    return [points[index] for index in sorted(points)]


def _model_shares(rows, filters, totals, *, complete):
    families: dict[str | None, dict[str, Any]] = {}
    api = totals["api_value"]
    for row in rows:
        key = row["key"]
        if filters.model and key not in filters.model:
            continue
        name = model_family(key) if isinstance(key, str) else None
        family = families.setdefault(
            name, {"tokens": 0, "cost": Fraction(0), "requests": 0, "failed": 0, "complete": True}
        )
        for field, value in (
            ("tokens", row["tokens"]),
            ("cost", _exact(row["api_value"], api.currency)),
            ("requests", row.get("requests")),
            ("failed", row.get("failed")),
        ):
            family[field] = (
                family[field] + value if family[field] is not None and value is not None else None
            )
        family["complete"] &= row.get("coverage") == "complete"
    return [
        {
            "name": name,
            "tokens": _percent(group["tokens"], totals["tokens"]) if complete else None,
            "cost": _percent(group["cost"], _exact(api)) if complete else None,
            "metrics": {
                **{
                    field: group[field] if complete else None
                    for field in ("tokens", "requests", "failed")
                },
                "complete": complete and group["complete"],
                "tokens_complete": complete and group["tokens"] is not None,
                "failure_pct": _percent(group["failed"], group["requests"]) if complete else None,
                "token_share_pct": _percent(group["tokens"], totals["tokens"])
                if complete
                else None,
            },
        }
        for name, group in sorted(
            families.items(), key=lambda item: (-(item[1]["cost"] or 0), item[0] or "")
        )
    ]


def _usage_figures(payload, filters, model_share_rows, *, complete):
    totals = payload["totals"]
    for group in payload.get("groups", []):
        included = not getattr(filters, filters.group, ()) or group.get("selected", False)
        group["complete"] = complete and group["coverage"] == "complete"
        group["tokens_complete"] = complete and group["tokens"] is not None
        group["token_share_pct"] = (
            _percent(group["tokens"], totals["tokens"]) if complete and included else None
        )
    previous = payload.get("previous")
    hosts = payload.get("facets", {}).get("host", [])
    for share_key, getter in (
        ("token_share_pct", lambda row: row["tokens"]),
        ("cost_share_pct", lambda row: _exact(row["api_value"], totals["api_value"].currency)),
    ):
        values = [getter(row) for row in hosts]
        total = (
            sum(value for value in values if value is not None)
            if complete and None not in values
            else None
        )
        for row, value in zip(hosts, values, strict=True):
            row[share_key] = _percent(value, total)
    classes = payload.get("classes", {})
    cache_read = next(
        (item["tokens"] for item in classes.get("items", []) if item["kind"] == "cache_read"), None
    )
    return {
        "comparison": _comparison(totals, previous["totals"]) if previous and complete else {},
        "cumulative": _cumulative(payload, filters) if complete else [],
        "model_shares": _model_shares(model_share_rows, filters, totals, complete=complete),
        "cache_read_pct": _percent(cache_read, totals["tokens"])
        if complete and classes.get("unsplit_tokens") == 0
        else None,
    }


class ScanBudget:
    def __init__(self, limit=400000):
        self.limit = limit
        self.scanned = 0

    def add(self, count):
        self.scanned += count
        if self.scanned > self.limit:
            raise UsageReadLimit("scan_over_limit")


def split_analysis(view, raw):
    sources = {
        (row.account_id, row.hour_utc, row.model, row.host_id, row.basis, row.priced): row
        for row in raw
    }
    result = []
    fields = {**MEASURES, "total_tokens": "tokens"}
    for row in view.rows:
        if row.agent:
            result.append(row)
            continue
        source = sources.get(
            (row.account_id, row.hour, row.model, row.host_id, row.basis, row.priced)
        )
        if source is None or not source.agent_parts:
            result.append(row)
            continue
        pieces = split_row(source, source.agent_parts)
        for piece in pieces:
            updates = {
                field: getattr(piece, name) if getattr(row, field) is not None else None
                for name, field in fields.items()
            }
            updates["agent"] = piece.agent
            updates["agent_split"] = True
            updates["agent_money_unknown"] = piece.agent_money_unknown
            updates["cost_usd"] = float(piece.cost_usd) if piece.cost_usd is not None else None
            if piece.agent_money_unknown and row.price_estimate is not None:
                updates["price_estimate"] = row.price_estimate.model_copy(
                    update={
                        "state": "unknown",
                        "low_usd": None,
                        "high_usd": None,
                        "cache_savings_low_usd": None,
                        "cache_savings_high_usd": None,
                        "missing": [*row.price_estimate.missing, "agents_money_over_total"],
                    }
                )
            elif len(pieces) > 1 and row.price_estimate is not None:
                updates["price_estimate"] = row.price_estimate.model_copy(
                    update={"missing": [*row.price_estimate.missing, "ambiguous_hour_cohort"]}
                )
            result.append(row.model_copy(update=updates))
    return result


def collect_window(
    reader,
    filters,
    baseline,
    owner,
    evidence,
    budget,
    *,
    only_days=False,
    yield_interval_s: float = 0.0,
) -> tuple[dict[str, Any], str | None]:
    contexts = {None: {}, "host": {}}
    price_index = (
        evidence.load_price_index(
            owner, int(reader.metadata.span.counted_from), reader.metadata.span.until
        )
        if evidence is not None
        else None
    )
    if baseline.cards:
        for view, raw in reader.chunks(include_agents=False):
            budget.add(getattr(raw, "scanned_count", len(raw)))
            for omit in contexts:
                rows = [
                    row
                    for row in view.rows
                    if omit == "host" or not filters.host or row.host_id in filters.host
                ]
                add_card_models(
                    contexts[omit], rows, reader.metadata, baseline, limit=CARD_MODEL_LIMIT
                )
            if yield_interval_s > 0:
                time.sleep(yield_interval_s)
    fold = AnalysisFold(reader.metadata, baseline, filters, contexts)
    try:
        for view, raw in reader.chunks():
            budget.add(getattr(raw, "scanned_count", len(raw)))
            if evidence is not None:
                evidence.attach_prices(owner, view, bounded=True, price_index=price_index)
            rows = split_analysis(view, raw)
            if only_days:
                fold.valuation_cache.clear()
                fold.add_days(
                    [
                        row
                        for row in (rows if filters.agent else view.rows)
                        if filters.matches(row)
                    ],
                    agent_rows=[row for row in rows if filters.matches(row)],
                    partial=view.partial and not any(row.reason for row in view.rows),
                )
                fold.valuation_cache.clear()
            else:
                fold.add(rows, main_rows=view.rows, partial=view.partial)
            if yield_interval_s > 0:
                time.sleep(yield_interval_s)
    except UsageReadLimit as exc:
        return fold.result(), str(exc)
    return fold.result(), None


def _spend_amounts_from_folds(
    spans: dict[str, Any], folds: dict[str, _PricingFold]
) -> dict[str, UsagePoolSpendAmount]:
    amounts: dict[str, UsagePoolSpendAmount] = {}
    for key, fold in folds.items():
        value = fold.result()["api_value"]
        if value.low is not None and spans[key].approx:
            # A partially overlapping opening hour has no reliable proration.
            value = value.model_copy(update={"state": "partial", "high": None})
        amounts[key] = UsagePoolSpendAmount(
            state=value.state,
            currency=value.currency,
            formatted=value.display(),
        )
    return amounts


def read_pool_spend(service, owner: str, accounts: set[str], tz: str, *, evidence=None):
    """Fold all four Pools tiles from a single bounded read of the visible accounts."""
    now = time.time()
    spans = {
        key: AnalysisFilter("account", key, tz).spans(now)[0]
        for key in ("d30", "today", "h24", "d7")
    }
    reader = service.analysis_reader(
        owner, account_ids=accounts, range_key="d30", tz=tz, now=now, span_override=spans["d30"]
    )
    baseline = service.pricing_store.read(owner) if service.pricing_store else PricingBaseline()
    # Flat-rate purchases and their private rates are outside the API spend tiles.
    classes = {**reader.metadata.account_cost_classes, **baseline.account_classes}
    billable = {
        account for account in accounts if classes.get(account) not in {"subscription", "prepaid"}
    }
    baseline = baseline.model_copy(update={"cards": []})
    folds = {}
    for key, span in spans.items():
        view_span = AnalysisSpan(
            requested_from=span.requested_from,
            counted_from=span.counted_from,
            until=span.until,
            approx=span.approx,
        )
        view = reader.metadata.model_copy(
            update={"span": view_span, "account_spans": dict.fromkeys(billable, view_span)}
        )
        folds[key] = _PricingFold(
            view,
            baseline,
            card_models={},
            include_components=False,
            include_payment=False,
            allow_partial_api_value=True,
        )

    budget = ScanBudget()
    price_index = (
        evidence.load_price_index(owner, int(spans["d30"].counted_from), spans["d30"].until)
        if evidence is not None and billable
        else None
    )
    for view, raw in reader.chunks(include_agents=False):
        budget.add(getattr(raw, "scanned_count", len(raw)))
        visible = [
            row for row in view.rows if row.account_id in billable and row.basis != "subscription"
        ]
        if evidence is not None and visible:
            evidence.attach_prices(owner, view, bounded=True, price_index=price_index)
        for key, fold in folds.items():
            selected = [row for row in visible if row.hour >= spans[key].counted_from]
            if any(row.coverage == "partial" or row.reason for row in selected):
                fold.view.partial = True
            fold.add(selected)

    return UsagePoolSpendView.model_validate(_spend_amounts_from_folds(spans, folds))


def read_pool_spend_and_board(
    service,
    owner: str,
    accounts: set[str],
    tz: str,
    *,
    money_range: RangeKey = "d7",
    evidence=None,
    now: float | None = None,
    yield_interval_s: float = 0.0,
) -> UsagePoolSpendView:
    """Serve spend KPIs, tile cost classes/money, and slim period costs from one stream."""
    from fastapi.encoders import jsonable_encoder

    now = time.time() if now is None else now
    spans = {
        key: AnalysisFilter("account", key, tz).spans(now)[0]
        for key in ("d30", "today", "h24", "d7")
    }
    in_30d_money = money_range in {"today", "h24", "d7", "d30"}
    money_span = (
        spans[money_range]
        if money_range in spans
        else AnalysisFilter("account", money_range, tz).spans(now)[0]
        if in_30d_money
        else None
    )
    reader = service.analysis_reader(
        owner, account_ids=accounts, range_key="d30", tz=tz, now=now, span_override=spans["d30"]
    )
    full_baseline = service.pricing_store.read(owner) if service.pricing_store else None
    spend_baseline = (full_baseline or PricingBaseline()).model_copy(update={"cards": []})
    classes = {
        **reader.metadata.account_cost_classes,
        **(full_baseline.account_classes if full_baseline else {}),
    }
    billable = {
        account for account in accounts if classes.get(account) not in {"subscription", "prepaid"}
    }
    folds = {}
    for key, span in spans.items():
        view_span = AnalysisSpan(
            requested_from=span.requested_from,
            counted_from=span.counted_from,
            until=span.until,
            approx=span.approx,
        )
        view = reader.metadata.model_copy(
            update={"span": view_span, "account_spans": dict.fromkeys(billable, view_span)}
        )
        folds[key] = _PricingFold(
            view,
            spend_baseline,
            card_models={},
            include_components=False,
            include_payment=False,
            allow_partial_api_value=True,
        )

    budget = ScanBudget()
    price_index = (
        evidence.load_price_index(owner, int(spans["d30"].counted_from), spans["d30"].until)
        if evidence is not None and (billable or (in_30d_money and full_baseline is not None))
        else None
    )
    money_rows = []
    money_partial = False
    for view, raw in reader.chunks(include_agents=False):
        budget.add(getattr(raw, "scanned_count", len(raw)))
        if (
            evidence is not None
            and view.rows
            and (billable or (money_span is not None and full_baseline is not None))
        ):
            evidence.attach_prices(owner, view, bounded=True, price_index=price_index)
        visible = [
            row for row in view.rows if row.account_id in billable and row.basis != "subscription"
        ]
        for key, fold in folds.items():
            selected = [row for row in visible if row.hour >= spans[key].counted_from]
            if any(row.coverage == "partial" or row.reason for row in selected):
                fold.view.partial = True
            fold.add(selected)
        if money_span is not None and full_baseline is not None:
            money_partial = money_partial or view.partial
            money_rows.extend(
                row for row in view.rows if money_span.counted_from <= row.hour < money_span.until
            )
        if yield_interval_s > 0:
            time.sleep(yield_interval_s)

    spend_amounts = _spend_amounts_from_folds(spans, folds)
    account_classes = {aid: classes.get(aid) for aid in sorted(accounts)}
    account_money: dict[str, Any] = {}
    if full_baseline is not None:
        if money_span is not None:
            money_view_span = AnalysisSpan(
                requested_from=money_span.requested_from,
                counted_from=money_span.counted_from,
                until=money_span.until,
                approx=money_span.approx,
            )
            money_view = reader.metadata.model_copy(
                update={
                    "generated_at": now,
                    "range": money_range,
                    "tz": tz,
                    "span": money_view_span,
                    "account_spans": dict.fromkeys(sorted(accounts), money_view_span),
                    "rows": money_rows,
                    "partial": money_partial,
                }
            )
            card_models: dict[tuple[str, int], set[str]] = {}
            if full_baseline.cards:
                add_card_models(
                    card_models, money_rows, money_view, full_baseline, limit=CARD_MODEL_LIMIT
                )
            money_fold = ValueUsageFold(money_view, full_baseline, card_models=card_models)
            money_fold.add(money_rows)
            projection = money_fold.result()
        else:
            analysis_view = service.analysis(
                owner,
                range_key=money_range,
                tz=tz,
                account_ids=accounts,
                now=now,
            )
            if evidence is not None:
                evidence.attach_prices(owner, analysis_view)
            projection = value_usage(analysis_view, full_baseline)
        account_money = jsonable_encoder(projection.get("account_money") or {})

    slim_period: list[dict[str, Any]] = []
    if accounts:
        period = service.activity(
            owner,
            range_key="period",
            tz=tz,
            board_accounts=accounts,
            include_models=False,
            board_details=False,
            include_previous=False,
            record_evidence=False,
            now=now,
        )
        slim_period = [
            {
                "account": item["account"],
                "span": item["span"],
                "mark": item["mark"],
                "totals": item["totals"],
            }
            for item in period.get("accounts", [])
            if item.get("account") in accounts
        ]

    return UsagePoolSpendView.model_validate(
        {
            **spend_amounts,
            "board": {
                "account_classes": account_classes,
                "account_money": account_money,
                "period_accounts": slim_period,
            },
        }
    )


def _usage_cache_version(service, owner: str, now: float) -> tuple[int, int, int]:
    pricing_rev = service.pricing_store.read(owner).revision if service.pricing_store else 0
    return (service.read_cache.version(owner), pricing_rev, int(now // 1800))


def cached_pool_spend(
    service,
    owner: str,
    accounts: set[str],
    tz: str,
    *,
    include_board: bool = False,
    money_range: RangeKey = "d7",
    evidence=None,
    now: float | None = None,
    ttl_s: float = 360.0,
    yield_interval_s: float = 0.0,
    record_tz: bool = True,
) -> dict[str, Any]:
    """Read spend KPIs (and optional board bundle) through the service read cache."""
    if record_tz:
        record_owner_tz(service, owner, tz)
    ts = time.time() if now is None else now
    accounts_key = tuple(sorted(accounts))
    cache_key = (
        "pool_spend",
        current_workspace_id(),
        owner,
        include_board,
        money_range if include_board else None,
        tz,
        accounts_key,
    )
    if not hasattr(service, "read_cache"):
        view = (
            read_pool_spend_and_board(
                service,
                owner,
                accounts,
                tz,
                money_range=money_range,
                evidence=evidence,
                now=ts,
                yield_interval_s=yield_interval_s,
            )
            if include_board
            else read_pool_spend(service, owner, accounts, tz, evidence=evidence)
        )
        return view.model_dump(exclude={"board"} if view.board is None else None)
    service.read_cache.remember_board_context(owner, tz, accounts, money_range)

    def compute() -> dict[str, Any]:
        view = (
            read_pool_spend_and_board(
                service,
                owner,
                accounts,
                tz,
                money_range=money_range,
                evidence=evidence,
                now=ts,
                yield_interval_s=yield_interval_s,
            )
            if include_board
            else read_pool_spend(service, owner, accounts, tz, evidence=evidence)
        )
        return view.model_dump(exclude={"board"} if view.board is None else None)

    return service.read_cache.get_or_compute(
        cache_key,
        version_token=_usage_cache_version(service, owner, ts),
        ttl_s=ttl_s,
        compute=compute,
    )


def cached_analysis_v2(
    service,
    owner: str,
    filters: AnalysisFilter,
    *,
    evidence=None,
    hours_only: bool = False,
    requests_configured: bool = False,
    now: float | None = None,
    ttl_s: float = 360.0,
    yield_interval_s: float = 0.0,
    record_tz: bool = True,
) -> bytes:
    """Compute or return pre-encoded JSON bytes for an analysis_v2 query."""
    import json

    from fastapi.encoders import jsonable_encoder

    if record_tz:
        record_owner_tz(service, owner, filters.tz)
    ts = time.time() if now is None else now
    cache_key = (
        "analysis_v2",
        current_workspace_id(),
        owner,
        hours_only,
        requests_configured,
        filters,
    )

    def compute() -> bytes:
        payload = read_analysis_v2(
            service,
            owner,
            filters,
            evidence=evidence,
            now=ts,
            hours_only=hours_only,
            yield_interval_s=yield_interval_s,
        )
        if hours_only:
            payload = {
                name: payload[name]
                for name in ("filter", "span", "complete", "incomplete_reason", "approx")
            } | {"hours": payload["hours"]}
        payload["requests_configured"] = requests_configured
        encoded = jsonable_encoder(display_values(payload))
        return json.dumps(encoded, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    return service.read_cache.get_or_compute(
        cache_key,
        version_token=_usage_cache_version(service, owner, ts),
        ttl_s=ttl_s,
        compute=compute,
        copy_result=False,
    )


def _load_persisted_tzs(service, owner: str, ws: int) -> list[str]:
    if not hasattr(service, "read_cache"):
        return []
    valid: list[str] = []
    snapshot_store = getattr(service, "snapshot_store", None)
    if snapshot_store is not None:
        with suppress(*_BEST_EFFORT_PREWARM_ERRORS):
            rows = snapshot_store.read(owner, prefix=_PREWARM_TZ_PREFIX)
            row = rows.get(_PREWARM_TZ_KEY) if isinstance(rows, dict) else None
            raw_tzs = row.get("tzs") if isinstance(row, dict) else None
            if isinstance(raw_tzs, list):
                for item in raw_tzs:
                    if not isinstance(item, str) or not item.strip():
                        continue
                    name = item.strip()
                    try:
                        ZoneInfo(name)
                    except (ZoneInfoNotFoundError, ValueError):
                        continue
                    if name not in valid:
                        valid.append(name)
    return service.read_cache.seed_recent_tzs(
        owner, valid, max_tzs=_DEFAULT_MAX_RECENT_TZS, workspace_id=ws
    )


def record_owner_tz(service, owner: str, tz: str, *, persist: bool = True) -> None:
    """Validate and record a recently requested IANA timezone for prewarming."""
    ZoneInfo(tz)
    if not hasattr(service, "read_cache"):
        return
    ws = current_workspace_id()
    if not service.read_cache.is_tz_seeded(owner, workspace_id=ws):
        _load_persisted_tzs(service, owner, ws)
    mru, changed = service.read_cache.record_recent_tz(
        owner, tz, max_tzs=_DEFAULT_MAX_RECENT_TZS, workspace_id=ws
    )
    snapshot_store = getattr(service, "snapshot_store", None)
    if changed and persist and snapshot_store is not None:
        ts_now = int(time.time())
        with suppress(*_BEST_EFFORT_PREWARM_ERRORS):
            snapshot_store.upsert(
                owner,
                _PREWARM_TZ_KEY,
                lambda _cur: {"schema_version": 1, "tzs": mru, "updated_at": ts_now},
            )


def resolve_prewarm_tzs(
    service,
    owner: str,
    *,
    scheduled_task_store=None,
    preferences_store=None,
    workspace_id: int | None = None,
) -> list[str]:
    """Return user's observed recent TZs (or explicit default TZ), never server local TZ."""
    ws = current_workspace_id() if workspace_id is None else workspace_id
    if hasattr(service, "read_cache"):
        if not service.read_cache.is_tz_seeded(owner, workspace_id=ws):
            _load_persisted_tzs(service, owner, ws)
        recent = service.read_cache.recent_tzs(owner, workspace_id=ws)
        if recent:
            return recent
    if scheduled_task_store is not None:
        with suppress(*_BEST_EFFORT_PREWARM_ERRORS):
            tz_name = scheduled_task_store.get_default_timezone(owner)
            if isinstance(tz_name, str) and tz_name.strip():
                ZoneInfo(tz_name.strip())
                return [tz_name.strip()]
    if preferences_store is not None:
        with suppress(*_BEST_EFFORT_PREWARM_ERRORS):
            prefs = preferences_store.get(owner) or {}
            settings = prefs.get("settings") if isinstance(prefs, dict) else None
            if isinstance(settings, dict):
                sched = settings.get("scheduled_tasks")
                tz_name = sched.get("default_timezone") if isinstance(sched, dict) else None
                if isinstance(tz_name, str) and tz_name.strip():
                    ZoneInfo(tz_name.strip())
                    return [tz_name.strip()]
    return []


def discover_prewarm_scopes(service, evidence=None, *, limit: int = 8) -> list[tuple[int, str]]:
    from omnigent.server.auth import RESERVED_USER_LOCAL

    scopes: list[tuple[int, str]] = []
    if evidence is not None and getattr(evidence, "store", None) is not None:
        with suppress(*_BEST_EFFORT_PREWARM_ERRORS):
            scopes.extend(evidence.store.report_log_scopes())
    with service._lock:
        for key in service._accounts:
            scope = (key[0], key[1])
            if scope not in scopes:
                scopes.append(scope)
    if not scopes:
        scopes.append((current_workspace_id(), RESERVED_USER_LOCAL))
    return scopes[:limit]


def prewarm_owner_usage_caches(
    service,
    owner: str,
    *,
    evidence=None,
    scheduled_task_store=None,
    preferences_store=None,
    workspace_id: int | None = None,
    include_board: bool = True,
    include_analysis: bool = True,
    yield_interval_s: float = 0.01,
) -> None:
    """Warm overview marks and user-observed TZ pool spend+board and 30d analysis caches."""
    from omnigent.db.db_models import workspace_scope

    ws = current_workspace_id() if workspace_id is None else workspace_id
    with workspace_scope(ws):
        ctx = service.read_cache.board_context(owner, workspace_id=ws)
        overview = service.overview(owner, include_marks=include_board, record_evidence=False)
        if not overview.accounts:
            return
        tzs = resolve_prewarm_tzs(
            service,
            owner,
            scheduled_task_store=scheduled_task_store,
            preferences_store=preferences_store,
            workspace_id=ws,
        )
        if not tzs:
            return
        if include_board:
            money_range: RangeKey = "d7"
            hidden: set[str] = set()
            if preferences_store is not None:
                with suppress(*_BEST_EFFORT_PREWARM_ERRORS):
                    prefs = preferences_store.get(owner) or {}
                    settings = prefs.get("settings") if isinstance(prefs, dict) else {}
                    usage_ctx = (
                        settings.get("usage_context") if isinstance(settings, dict) else None
                    )
                    board = usage_ctx.get("board") if isinstance(usage_ctx, dict) else None
                    if isinstance(board, dict):
                        raw_hidden = board.get("hidden")
                        if isinstance(raw_hidden, list):
                            hidden = {item for item in raw_hidden if isinstance(item, str)}
                        raw_range = board.get("range")
                        if isinstance(raw_range, dict) and raw_range.get("key") in {
                            "today",
                            "h24",
                            "d7",
                            "d30",
                            "d90",
                        }:
                            money_range = raw_range["key"]
            visible = (
                set(ctx[1])
                if ctx is not None
                else {a.id for a in overview.accounts if a.id not in hidden}
            )
            if ctx is not None and ctx[2] in {"today", "h24", "d7", "d30", "d90"}:
                money_range = ctx[2]  # type: ignore[assignment]
            if visible:
                for tz in tzs:
                    cached_pool_spend(
                        service,
                        owner,
                        visible,
                        tz,
                        include_board=True,
                        money_range=money_range,
                        evidence=evidence,
                        ttl_s=360.0,
                        yield_interval_s=yield_interval_s,
                        record_tz=False,
                    )
        if include_analysis:
            requests_configured = bool(
                service.requests_store is not None and service.usage_enabled
            )
            for tz in tzs:
                cached_analysis_v2(
                    service,
                    owner,
                    AnalysisFilter("account", "d30", tz=tz, include=("previous",)),
                    evidence=evidence,
                    hours_only=False,
                    requests_configured=requests_configured,
                    ttl_s=360.0,
                    yield_interval_s=yield_interval_s,
                    record_tz=False,
                )


def read_analysis_v2(
    service,
    owner,
    filters: AnalysisFilter,
    *,
    evidence=None,
    now=None,
    chunk_size=2000,
    hours_only=False,
    yield_interval_s: float = 0.0,
):
    now = time.time() if now is None else now
    baseline = service.pricing_store.read(owner) if service.pricing_store else PricingBaseline()
    budget = ScanBudget()
    current, previous = filters.spans(now)
    payload: dict[str, Any] = {}
    reason = None
    root_reader = service.analysis_reader(
        owner,
        range_key=filters.range,
        tz=filters.tz,
        from_date=filters.from_date,
        to_date=filters.to_date,
        now=now,
        span_override=current,
        chunk_size=chunk_size,
    )
    for prior, span in ((False, current), (True, previous)):
        if prior and "previous" not in filters.include:
            break
        reader = root_reader if not prior else root_reader.for_span(span)
        try:
            result, incomplete = collect_window(
                reader,
                filters,
                baseline,
                owner,
                evidence,
                budget,
                yield_interval_s=yield_interval_s,
            )
        except UsageReadLimit as exc:
            result = AnalysisFold(
                reader.metadata,
                baseline.model_copy(update={"cards": []}),
                filters,
                {None: {}, "host": {}},
            ).result()
            incomplete = str(exc)
        reason = reason or incomplete
        if not prior:
            payload = result
        else:
            payload["previous"] = {name: result[name] for name in ("span", "totals", "series")}
        if reason:
            break
    payload["hours"] = [
        hour
        for day in payload.get("days", [])
        if day["day"] == filters.day
        for hour in day["hours"]
        if hour["last_at"] is not None
    ]
    if filters.day and filters.range != "custom" and reason is None and not hours_only:
        all_days = replace(filters, day=None, include=())
        span, _ = all_days.spans(now)
        try:
            daily, incomplete = collect_window(
                root_reader.for_span(span),
                all_days,
                baseline,
                owner,
                evidence,
                budget,
                only_days=True,
                yield_interval_s=yield_interval_s,
            )
            payload["days"] = daily["days"]
            reason = reason or incomplete
        except UsageReadLimit as exc:
            reason = str(exc)
    model_share_rows = payload.pop("model_share_rows", [])
    return {
        **payload,
        **(
            {}
            if hours_only
            else _usage_figures(payload, filters, model_share_rows, complete=reason is None)
        ),
        "generated_at": now,
        "filter": filters.echo(),
        "tz": filters.tz,
        "complete": reason is None,
        "incomplete_reason": reason,
        "approx": current.approx,
    }
