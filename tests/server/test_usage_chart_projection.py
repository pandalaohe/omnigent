from datetime import datetime
from zoneinfo import ZoneInfo

from omnigent.usage.ranges import range_spans
from omnigent.usage.usage_chart import ChartPeriod, usage_chart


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
