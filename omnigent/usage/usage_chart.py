"""Money and token chart values from owner-scoped, already attributed activity."""

from bisect import bisect_left
from collections import defaultdict
from datetime import datetime, time, timedelta
from fractions import Fraction
from math import ceil
from zoneinfo import ZoneInfo

from omnigent.usage.contract import (
    AnalysisSpan,
    BucketUnit,
    ChartPoint,
    UsageAnalysisView,
    UsageChart,
)
from omnigent.usage.ranges import Span, wall_hour_slot


class ChartPeriod:
    def __init__(self, span: Span | AnalysisSpan, zone: ZoneInfo, unit: BucketUnit):
        self.span = span
        self.zone = zone
        self.unit = unit
        self.money: dict[int, Fraction] = defaultdict(Fraction)
        self.tokens: dict[int, int] = defaultdict(int)
        self.token_gaps: set[int] = set()
        self._first_day = datetime.fromtimestamp(span.requested_from, zone).date()
        self.hour_axis: dict[int, int] = {}
        if unit == "hour":
            for at in range(span.counted_from, ceil(span.until), 3600):
                # Repeated fall-back hours share a bucket at their first occurrence.
                self.hour_axis.setdefault(self.slot(at), at)

    def slot(self, hour: int) -> int:
        if self.unit == "hour":
            return wall_hour_slot(hour, self._first_day, self.zone)
        local = datetime.fromtimestamp(hour, self.zone)
        return (local.date() - self._first_day).days

    def time_at(self, slot: int) -> int:
        if self.unit == "hour":
            return self.hour_axis[slot]
        day = self._first_day + timedelta(days=slot)
        return int(datetime.combine(day, time(), self.zone).timestamp())

    def add(
        self,
        hour: int,
        money: float | None,
        tokens: int | None,
        *,
        token_incomplete: bool | None = None,
    ) -> None:
        if not self.span.counted_from <= hour < self.span.until:
            return
        slot = self.slot(hour)
        if money is not None:
            self.money[slot] += Fraction(str(money))
        if tokens is not None:
            self.tokens[slot] += tokens
        incomplete = tokens is None if token_incomplete is None else token_incomplete
        if incomplete:
            self.token_gaps.add(slot)


def _points(
    current: ChartPeriod,
    values: dict[int, int | Fraction],
    aligned: dict[int, int | Fraction],
    slots: list[int],
    current_gaps: set[int] | None = None,
    prior_gaps: set[int] | None = None,
) -> list[ChartPoint]:
    running: int | Fraction = 0
    previous: int | Fraction = 0
    seen_current = seen_prior = False
    now_incomplete = previous_incomplete = False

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
        point: ChartPoint = {
            "at": current.time_at(slot),
            "now": number(running) if seen_current else None,
            "previous": number(previous) if seen_prior else None,
            "bucket": number(bucket) if bucket is not None else None,
        }
        if current_gaps is not None and prior_gaps is not None:
            if slot in current_gaps:
                point["bucket_incomplete"] = now_incomplete = True
            previous_incomplete |= slot in prior_gaps
            if now_incomplete:
                point["now_incomplete"] = True
            if previous_incomplete:
                point["previous_incomplete"] = True
        points.append(point)
    return points


def usage_chart(
    current: ChartPeriod,
    prior: ChartPeriod | None,
    *,
    mark: str | None,
    previous_mark: str | None,
) -> UsageChart:
    slots = current.money.keys() | current.tokens.keys() | current.token_gaps
    prior_money: dict[int, int | Fraction] = defaultdict(int)
    prior_tokens: dict[int, int | Fraction] = defaultdict(int)
    prior_gaps: set[int] = set()
    if prior is not None:
        for slot, target in _aligned_slots(current, prior):
            if slot in prior.money:
                prior_money[target] += prior.money[slot]
            if slot in prior.tokens:
                prior_tokens[target] += prior.tokens[slot]
            if slot in prior.token_gaps:
                prior_gaps.add(target)
            slots.add(target)
    axis = sorted(slots)
    return {
        "bucket_unit": current.unit,
        "tz": current.zone.key,
        "mark": mark,
        "previous_mark": previous_mark,
        "money": _points(current, dict(current.money), prior_money, axis),
        "tokens": _points(
            current, dict(current.tokens), prior_tokens, axis, current.token_gaps, prior_gaps
        ),
    }


def _aligned_slots(current: ChartPeriod, prior: ChartPeriod):
    last = current.slot(ceil(current.span.until) - 1)
    if last < 0:
        return
    clock_hours = sorted(current.hour_axis)
    for slot in prior.money.keys() | prior.tokens.keys() | prior.token_gaps:
        if current.unit == "hour":
            # A spring-forward gap carries forward into the next real hour.
            index = bisect_left(clock_hours, slot)
            if index < len(clock_hours):
                yield slot, clock_hours[index]
        else:
            yield slot, min(slot, last)


def combined_usage_chart(
    span: Span,
    periods: list[tuple[ChartPeriod, ChartPeriod | None]],
    *,
    mark: str | None,
    previous_mark: str | None,
) -> UsageChart | None:
    if not periods:
        return None
    first, _ = periods[0]
    current = ChartPeriod(span, first.zone, first.unit)
    prior = ChartPeriod(span, first.zone, first.unit)

    def merge(destination, source, slot, at):
        target = destination.slot(at)
        if slot in source.money:
            destination.money[target] += source.money[slot]
        if slot in source.tokens:
            destination.tokens[target] += source.tokens[slot]
        if slot in source.token_gaps:
            destination.token_gaps.add(target)

    for window, previous in periods:
        for slot in window.money.keys() | window.tokens.keys() | window.token_gaps:
            merge(current, window, slot, window.time_at(slot))
        if previous is not None:
            for slot, aligned in _aligned_slots(window, previous):
                merge(prior, previous, slot, window.time_at(aligned))
    return usage_chart(current, prior, mark=mark, previous_mark=previous_mark)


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
            result.add(
                row.hour,
                money,
                tokens,
                token_incomplete=row.contributes_usage
                and (tokens is None or row.coverage == "partial" or view.truncated),
            )
            unpriced |= row.contributes_money and money is None
            estimated |= money is not None and row.basis in {"subscription", "list"}
        return result, "≥" if unpriced or view.partial else "~" if estimated else None

    window, mark = period(current)
    previous, previous_mark = period(prior) if prior is not None else (None, None)
    return usage_chart(window, previous, mark=mark, previous_mark=previous_mark)
