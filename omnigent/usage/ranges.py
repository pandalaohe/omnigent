"""Calendar ranges and non-overlapping UTC-hour accounting boundaries."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from math import ceil, floor
from typing import Literal
from zoneinfo import ZoneInfo

from omnigent.usage.contract import UsagePeriodView

RangeKey = Literal["today", "h24", "d7", "period", "d30", "d90", "custom"]


def wall_hour_slot(at: int, first_day: date, zone: ZoneInfo) -> int:
    local = datetime.fromtimestamp(at, zone)
    return (local.date() - first_day).days * 24 + local.hour


def _prior_wall_cutoff(local_now: datetime, zone: ZoneInfo) -> float:
    wall = local_now.replace(tzinfo=None) - timedelta(days=1)
    stamps = sorted(wall.replace(tzinfo=zone, fold=fold).timestamp() for fold in (0, 1))

    def local_clock(stamp: float) -> datetime:
        return datetime.fromtimestamp(stamp, zone).replace(tzinfo=None)

    if local_clock(stamps[-1]) == wall:
        # The comparison includes both occurrences of a repeated hour.
        return stamps[-1]
    # A missing hour contributes no bucket. End precisely at the transition,
    # before any readings from the next real hour enter the prior span.
    interval = range(int(stamps[0]), ceil(stamps[-1]) + 1)
    return interval[bisect_left(interval, wall, key=local_clock)]


@dataclass(frozen=True)
class Span:
    requested_from: float
    counted_from: int
    until: float
    approx: bool

    @classmethod
    def starting(cls, start: float, until: float) -> Span:
        counted = int(start // 3600) * 3600
        return cls(start, counted, until, counted != start)


def range_spans(
    key: RangeKey,
    now: float,
    zone: ZoneInfo,
    *,
    from_date: date | None = None,
    to_date: date | None = None,
    period: UsagePeriodView | None = None,
) -> tuple[Span, Span]:
    local_now = datetime.fromtimestamp(now, zone)

    def midnight(day: date) -> float:
        return datetime.combine(day, time(), zone).timestamp()

    end = now
    if key == "today":
        start = midnight(local_now.date())
    elif key == "h24":
        start = now - 86400
    elif key in {"d7", "d30", "d90"}:
        days = {"d7": 7, "d30": 30, "d90": 90}[key]
        start = midnight(local_now.date() - timedelta(days=days - 1))
    elif key == "period":
        start = period.start if period is not None else now - 30 * 86400
    elif key == "custom":
        if (
            from_date is None
            or to_date is None
            or from_date > to_date
            or to_date > local_now.date()
        ):
            raise ValueError("Custom needs from <= to <= today")
        start = midnight(from_date)
        end = min(now, midnight(to_date + timedelta(days=1)))
    else:
        raise ValueError("Unknown usage range")
    current = Span.starting(start, end)
    if key == "today":
        previous_day = local_now.date() - timedelta(days=1)
        previous_start = midnight(previous_day)
        previous_end = _prior_wall_cutoff(local_now, zone)
        last_hour = (ceil(now) - 1) // 3600 * 3600
        last_slot = wall_hour_slot(last_hour, local_now.date(), zone)
        prior_hours = range(floor(previous_start / 3600) * 3600, ceil(previous_end), 3600)
        # At the start of a repeated hour, neither prior copy belongs to the
        # comparison until the current chart actually has that wall-hour slot.
        previous_end = next(
            (hour for hour in prior_hours if wall_hour_slot(hour, previous_day, zone) > last_slot),
            previous_end,
        )
        previous = Span.starting(previous_start, previous_end)
    else:
        # The previous span ends at the accounting boundary, with the same
        # number of hourly starts even when the end is inside an hour.
        counted_length = ceil((end - current.counted_from) / 3600) * 3600
        previous = Span(
            current.counted_from - counted_length,
            current.counted_from - counted_length,
            current.counted_from,
            False,
        )
    return current, previous


def bucket_start(hour: int, span: Span, zone: ZoneInfo) -> int:
    length = span.until - span.requested_from
    if length <= 48 * 3600:
        return hour
    local = datetime.fromtimestamp(hour, zone)
    day = local.date()
    if length > 45 * 86400:
        day -= timedelta(days=day.weekday())
    return int(datetime.combine(day, time(), zone).timestamp())
