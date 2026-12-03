from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from omnigent.usage.ranges import Span, range_spans
from omnigent.usage.usage_chart import ChartPeriod, combined_usage_chart, usage_chart


def test_token_chart_marks_bucket_and_running_minima_independently():
    zone = ZoneInfo("UTC")
    current, previous = range_spans(
        "today", datetime(2026, 6, 1, 3, tzinfo=zone).timestamp(), zone
    )
    now, prior = ChartPeriod(current, zone, "hour"), ChartPeriod(previous, zone, "hour")
    now.add(current.counted_from, None, 30)
    now.add(current.counted_from, 1, None)
    now.add(current.counted_from + 3600, None, 10)
    prior.add(previous.counted_from + 3600, None, 15, token_incomplete=True)
    chart = usage_chart(now, prior, mark=None, previous_mark=None)["tokens"]
    assert chart[0]["bucket"] == 30
    assert chart[0]["bucket_incomplete"] is True
    assert chart[1]["now"] == 40
    assert chart[1]["now_incomplete"] is True
    assert chart[1]["previous"] == 15
    assert chart[1]["previous_incomplete"] is True
    assert chart[1].get("bucket_incomplete", False) is False


def test_today_aligns_prior_by_local_clock_through_spring_gap():
    zone = ZoneInfo("America/New_York")
    current, previous = range_spans(
        "today", datetime(2026, 3, 8, 6, tzinfo=zone).timestamp(), zone
    )
    now, prior = ChartPeriod(current, zone, "hour"), ChartPeriod(previous, zone, "hour")
    for hour in (2, 3, 4, 5):
        prior.add(int(datetime(2026, 3, 7, hour, tzinfo=zone).timestamp()), None, hour)
    points = usage_chart(now, prior, mark=None, previous_mark=None)["tokens"]
    assert [(datetime.fromtimestamp(p["at"], zone).hour, p["previous"]) for p in points] == [
        (3, 5),
        (4, 9),
        (5, 14),
    ]


def test_today_combines_repeated_wall_hours_once():
    zone = ZoneInfo("America/New_York")
    current, _ = range_spans("today", datetime(2026, 11, 1, 4, tzinfo=zone).timestamp(), zone)
    now = ChartPeriod(current, zone, "hour")
    for fold in (0, 1):
        now.add(int(datetime(2026, 11, 1, 1, tzinfo=zone, fold=fold).timestamp()), None, 7)
    points = usage_chart(now, None, mark=None, previous_mark=None)["tokens"]
    assert [(datetime.fromtimestamp(p["at"], zone).hour, p["bucket"]) for p in points] == [(1, 14)]


def test_board_chart_aligns_previous_to_each_account_start_before_summing():
    zone = ZoneInfo("UTC")
    start = int(datetime(2026, 6, 1, tzinfo=zone).timestamp())
    day = 86400
    board_span = Span.starting(start, start + 3 * day)
    first = ChartPeriod(board_span, zone, "day")
    first_prior = ChartPeriod(Span.starting(start - 3 * day, start), zone, "day")
    second = ChartPeriod(Span.starting(start + day, start + 3 * day), zone, "day")
    second_prior = ChartPeriod(Span.starting(start - day, start + day), zone, "day")
    first.add(start, 1, 100)
    first_prior.add(start - 3 * day, 2, 200)
    second.add(start + day, 3, 300)
    second_prior.add(start - day, 5, 500)
    chart = combined_usage_chart(
        board_span, [(first, first_prior), (second, second_prior)], mark=None, previous_mark=None
    )
    assert chart is not None
    assert [(row["at"], row["now"], row["previous"]) for row in chart["money"]] == [
        (start, 1, 2),
        (start + day, 4, 7),
    ]
    assert chart["tokens"][-1]["now"] == 400
    assert chart["tokens"][-1]["previous"] == 700


@pytest.mark.parametrize(
    ("day", "hour", "minute", "prior_hours", "expected"),
    [
        ((2026, 3, 9), 2, 30, [(1, 0, 30), (3, 0, 40)], 30),
        ((2026, 11, 2), 1, 30, [(1, 0, 30), (1, 1, 40)], 70),
        ((2026, 11, 2), 1, 0, [(0, 0, 10), (1, 0, 30), (1, 1, 40)], 10),
    ],
    ids=["after-spring-gap", "after-fall-repeat", "at-start-of-fall-repeat"],
)
def test_today_prior_total_agrees_with_chart_on_the_day_after_dst(
    day, hour, minute, prior_hours, expected
):
    zone = ZoneInfo("America/New_York")
    current, previous = range_spans(
        "today", datetime(*day, hour, minute, tzinfo=zone).timestamp(), zone
    )
    now, prior = ChartPeriod(current, zone, "hour"), ChartPeriod(previous, zone, "hour")
    prior_day = datetime.fromtimestamp(previous.requested_from, zone)
    accepted = 0
    for local_hour, fold, tokens in prior_hours:
        at = int(prior_day.replace(hour=local_hour, fold=fold).timestamp())
        if previous.counted_from <= at < previous.until:
            accepted += tokens
        prior.add(at, None, tokens)
    points = usage_chart(now, prior, mark=None, previous_mark=None)["tokens"]
    assert accepted == points[-1]["previous"] == expected
