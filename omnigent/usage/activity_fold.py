"""Sufficient statistics for the existing activity response."""

from collections import defaultdict
from dataclasses import asdict
from fractions import Fraction
from math import floor
from typing import Any

from omnigent.stores.usage_hours_store import COUNTED_BASES
from omnigent.usage.ranges import Span, bucket_start
from omnigent.usage.usage_chart import ChartPeriod, combined_usage_chart


def host_usage_share(
    total_tokens: int | None, total_cost: float | None, tokens: int | None, cost: float | None
) -> int | None:
    whole, part = (total_tokens, tokens) if total_tokens is not None else (total_cost, cost)
    if not whole or part is None:
        return None
    return min(100, max(0, floor(part * 100 / whole + 0.5)))


class TotalsFold:
    def __init__(self, *, metered=True):
        self.cost = Fraction(0)
        self.counted = Fraction(0)
        self.covered_cost = Fraction(0)
        self.covered_tokens = 0
        self.tokens = 0
        self.known_tokens = True
        self.positive_priced_tokens = True
        self.priced = False
        self.unpriced = self.partial = self.requests = self.failed = self.failures = self.rows = 0
        self.reasons = defaultdict(int)
        self.last = None
        self.metered = TotalsFold(metered=False) if metered else None

    def add(self, rows):
        for row in rows:
            self.rows += 1
            self.cost += Fraction(str(row.cost_usd))
            self.priced = self.priced or row.priced
            self.unpriced += not row.priced
            self.partial += row.coverage == "partial"
            self.last = max(self.last or 0, row.updated_at)
            self.tokens += row.total_tokens or 0
            self.known_tokens = self.known_tokens and row.total_tokens is not None
            if row.priced:
                self.positive_priced_tokens = (
                    self.positive_priced_tokens and (row.total_tokens or 0) > 0
                )
            if row.priced and row.basis in COUNTED_BASES:
                self.counted += Fraction(str(row.cost_usd))
            if row.priced and (row.total_tokens or 0) > 0:
                self.covered_cost += Fraction(str(row.cost_usd))
                self.covered_tokens += row.total_tokens
            if row.requests is not None and row.failed is not None:
                self.failures += 1
                self.requests += row.requests
                self.failed += row.failed
                for reason, count in (row.reasons or {}).items():
                    self.reasons[reason] += count
            if self.metered is not None and row.basis in COUNTED_BASES:
                self.metered.add([row])

    def merge(self, other: "TotalsFold"):
        for field in (
            "cost",
            "counted",
            "covered_cost",
            "covered_tokens",
            "tokens",
            "unpriced",
            "partial",
            "requests",
            "failed",
            "failures",
            "rows",
        ):
            setattr(self, field, getattr(self, field) + getattr(other, field))
        self.known_tokens &= other.known_tokens
        self.positive_priced_tokens &= other.positive_priced_tokens
        self.priced |= other.priced
        if other.last is not None:
            self.last = max(self.last or 0, other.last)
        for reason, count in other.reasons.items():
            self.reasons[reason] += count
        if self.metered is not None and other.metered is not None:
            self.metered.merge(other.metered)

    def result(self) -> dict[str, Any]:
        result = {
            "cost_usd": float(self.cost) if self.priced else None,
            "counted_cost_usd": float(self.counted),
            "tokens": (self.tokens or None) if self.known_tokens else None,
            "unpriced": self.unpriced,
            "partial_rows": self.partial,
            "per_million": float(self.covered_cost / self.covered_tokens * 1000000)
            if self.covered_tokens
            else None,
            "covered_cost_usd": float(self.covered_cost),
            "covered_tokens": self.covered_tokens,
            "cost_coverage_pct": float(self.covered_cost / self.cost * 100)
            if self.cost > 0
            else None,
            "tokens_complete": bool(self.rows) and self.positive_priced_tokens,
            "requests": self.requests if self.failures else None,
            "failed": self.failed if self.failures else None,
            "failure_pct": self.failed / self.requests * 100 if self.requests else None,
            "reasons": dict(self.reasons),
            "last_at": self.last,
        }
        if self.metered is not None:
            result["metered"] = self.metered.result()
        return result


class ActivityFold:
    def __init__(self, span, zone, chart_unit=None, *, metered_chart=False):
        self.span, self.zone = span, zone
        self.total = TotalsFold()
        self.series = {}
        self.non_counted = False
        self.unpriced = False
        self.chart = ChartPeriod(span, zone, chart_unit) if chart_unit is not None else None
        self.metered_chart = metered_chart

    def add(self, rows):
        selected = [
            row for row in rows if self.span.counted_from <= row.hour_utc < self.span.until
        ]
        self.total.add(selected)
        for row in selected:
            if self.chart is not None:
                self.chart.add(
                    row.hour_utc,
                    row.cost_usd
                    if row.priced and (not self.metered_chart or row.basis in COUNTED_BASES)
                    else None,
                    row.total_tokens,
                    token_incomplete=row.total_tokens is None or row.coverage == "partial",
                )
            self.non_counted = self.non_counted or row.basis not in COUNTED_BASES
            self.unpriced = self.unpriced or not row.priced
            key = bucket_start(row.hour_utc, self.span, self.zone)
            if key not in self.series:
                self.series[key] = TotalsFold()
            self.series[key].add([row])

    def result(self):
        return {
            "span": asdict(self.span),
            "mark": "~"
            if self.non_counted
            else "≥"
            if self.unpriced
            else "≈"
            if self.total.rows and self.span.approx
            else None,
            "totals": self.total.result(),
            "series": [{"at": at, **value.result()} for at, value in sorted(self.series.items())],
        }


def activity_models(folds, total):
    models = []
    for model, fold in sorted(folds.items()):
        figures = fold.result()
        cost = figures["cost_usd"]
        models.append(
            {
                "model": model,
                **figures,
                "cost_share_pct": cost * 100 / total["cost_usd"]
                if cost is not None and total["cost_usd"]
                else None,
            }
        )
    return models


def activity_hosts(folds, total):
    hosts = []
    for host, fold in sorted(folds.items()):
        figures = fold.result()
        hosts.append(
            {
                "host_id": host,
                **figures,
                "share_pct": host_usage_share(
                    total["tokens"], total["cost_usd"], figures["tokens"], figures["cost_usd"]
                ),
            }
        )
    return hosts


def board_activity(windows, models_by_account, hosts_by_account):
    if not windows:
        return None
    current = [window for window, _ in windows]
    span = Span(
        requested_from=min(window.span.requested_from for window in current),
        counted_from=min(window.span.counted_from for window in current),
        until=max(window.span.until for window in current),
        approx=any(window.span.approx for window in current),
    )
    combined = TotalsFold()
    models, hosts = defaultdict(TotalsFold), defaultdict(TotalsFold)
    for window in current:
        combined.merge(window.total)
    for account_models in models_by_account:
        for name, fold in account_models.items():
            models[name].merge(fold)
    for account_hosts in hosts_by_account:
        for name, fold in account_hosts.items():
            hosts[name].merge(fold)
    totals = combined.result()
    if totals["cost_usd"] is not None and totals["metered"]["cost_usd"] is None:
        totals["metered"]["cost_usd"] = 0.0

    def mark(periods):
        if any(period.non_counted for period in periods):
            return "~"
        if any(period.unpriced for period in periods):
            return "≥"
        return "≈" if any(period.total.rows and period.span.approx for period in periods) else None

    current_mark = mark(current)
    chart = combined_usage_chart(
        span,
        [
            (window.chart, previous.chart)
            for window, previous in windows
            if window.chart is not None
        ],
        mark=current_mark,
        previous_mark=mark([previous for _, previous in windows]),
    )
    return {
        "span": asdict(span),
        "mark": current_mark,
        "totals": totals,
        "models": activity_models(models, totals),
        "hosts": activity_hosts(hosts, totals),
        "chart": chart,
    }
