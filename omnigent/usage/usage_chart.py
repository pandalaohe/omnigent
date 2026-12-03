"""Money and token chart values from owner-scoped, already attributed activity."""

from collections import defaultdict
from datetime import datetime, time, timedelta
from fractions import Fraction
from math import ceil
from typing import Literal, TypedDict
from zoneinfo import ZoneInfo

from omnigent.usage.contract import AnalysisSpan, UsageAnalysisView
from omnigent.usage.ranges import Span

BucketUnit = Literal["hour", "day"]


class ChartPoint(TypedDict):
    at: int
    now: int | float | None
    previous: int | float | None
    bucket: int | float | None


class UsageChart(TypedDict):
    bucket_unit: BucketUnit
    tz: str
    mark: str | None
    previous_mark: str | None
    money: list[ChartPoint]
    tokens: list[ChartPoint]


class ChartPeriod:
    def __init__(self, span: Span | AnalysisSpan, zone: ZoneInfo, unit: BucketUnit):
        self.span = span
        self.zone = zone
        self.unit = unit
        self.money: dict[int, Fraction] = defaultdict(Fraction)
        self.tokens: dict[int, int] = defaultdict(int)
        self._first_day = datetime.fromtimestamp(span.counted_from, zone).date()

    def slot(self, hour: int) -> int:
        if self.unit == "hour":
            return (hour - self.span.counted_from) // 3600
        return (datetime.fromtimestamp(hour, self.zone).date() - self._first_day).days

    def time_at(self, slot: int) -> int:
        if self.unit == "hour":
            return self.span.counted_from + slot * 3600
        day = self._first_day + timedelta(days=slot)
        return int(datetime.combine(day, time(), self.zone).timestamp())

    def add(self, hour: int, money: float | None, tokens: int | None) -> None:
        if not self.span.counted_from <= hour < self.span.until:
            return
        slot = self.slot(hour)
        if money is not None:
            self.money[slot] += Fraction(str(money))
        if tokens is not None:
            self.tokens[slot] += tokens


def _points(
    current: ChartPeriod,
    values: dict[int, int | Fraction],
    prior: dict[int, int | Fraction],
    slots: list[int],
    last: int,
) -> list[ChartPoint]:
    aligned: dict[int, int | Fraction] = defaultdict(int)
    for slot, value in prior.items():
        # The prior calendar day can contain one extra hour through DST.
        aligned[min(slot, last)] += value
    running: int | Fraction = 0
    previous: int | Fraction = 0
    seen_current = seen_prior = False

    def number(value: int | Fraction) -> int | float:
        return float(value) if isinstance(value, Fraction) else value

    points: list[ChartPoint] = []
    for slot in slots:
        bucket = values.get(slot)
        if bucket is not None:
            seen_current = True
            running += bucket
        if slot in aligned:
            seen_prior = True
            previous += aligned[slot]
        points.append(
            {
                "at": current.time_at(slot),
                "now": number(running) if seen_current else None,
                "previous": number(previous) if seen_prior else None,
                "bucket": number(bucket) if bucket is not None else None,
            }
        )
    return points


def usage_chart(
    current: ChartPeriod,
    prior: ChartPeriod | None,
    *,
    mark: str | None,
    previous_mark: str | None,
) -> UsageChart:
    last = current.slot(ceil(current.span.until) - 1)
    slots = current.money.keys() | current.tokens.keys()
    if prior is not None and last >= 0:
        slots.update(min(slot, last) for slot in prior.money.keys() | prior.tokens.keys())
    axis = sorted(slots)
    return {
        "bucket_unit": current.unit,
        "tz": current.zone.key,
        "mark": mark,
        "previous_mark": previous_mark,
        "money": _points(
            current, dict(current.money), dict(prior.money) if prior else {}, axis, last
        ),
        "tokens": _points(
            current, dict(current.tokens), dict(prior.tokens) if prior else {}, axis, last
        ),
    }


def pool_usage_chart(
    current: UsageAnalysisView,
    prior: UsageAnalysisView | None,
    account: str,
    focus: str,
) -> UsageChart | None:
    matches = [
        pool
        for pool in current.pool_catalog
        if pool.parent_account_id == account and focus in {pool.pool_id, pool.display_name}
    ]
    if len(matches) != 1 or not matches[0].usage_available:
        return None
    pool_id = matches[0].pool_id
    zone = ZoneInfo(current.tz)
    unit: BucketUnit = "hour" if current.range == "today" else "day"

    def period(view: UsageAnalysisView) -> tuple[ChartPeriod, str | None]:
        result = ChartPeriod(view.account_spans.get(account, view.span), zone, unit)
        unpriced = estimated = False
        for row in view.rows:
            if (
                row.parent_account_id != account
                or row.pool_id != pool_id
                or row.channel not in {"usage", "metered_cost"}
            ):
                continue
            money = row.cost_usd if row.contributes_money else None
            tokens = row.tokens if row.contributes_usage else None
            result.add(row.hour, money, tokens)
            unpriced |= row.contributes_money and money is None
            estimated |= money is not None and row.basis in {"subscription", "list"}
        return result, "≥" if unpriced or view.partial else "~" if estimated else None

    window, mark = period(current)
    previous, previous_mark = period(prior) if prior is not None else (None, None)
    return usage_chart(window, previous, mark=mark, previous_mark=previous_mark)
