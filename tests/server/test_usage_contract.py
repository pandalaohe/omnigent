"""The provider-neutral usage report accepts newer fields without inventing data."""

import pytest
from pydantic import ValidationError

from omnigent.usage.contract import UsageReport, UsageReportV2, UsageWindow, next_mark, period_of


def _window(window_id="weekly", **changes):
    return {
        "id": window_id,
        "kind": "weekly",
        "percent_used": 40,
        "window_minutes": 10_080,
        "resets_at": 2_000_000,
        **changes,
    }


def _report(**changes):
    return {
        "schema_version": 1,
        "observed_at": 1_999_000,
        "status": "available",
        "windows": [_window()],
        **changes,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "unavailable"},
        {"windows": []},
        {"windows": [_window("other")]},
        {"windows": [_window(percent_used=100)]},
        {"windows": [_window(percent_used=None, used_value=1)]},
        {"windows": [_window(percent_used=float("inf"))]},
        {"observed_at": 1_999_002},
    ],
)
def test_v2_lockout_retirement_requires_a_measured_recovery(changes):
    with pytest.raises(ValidationError):
        UsageReportV2.model_validate(
            _report(
                schema_version=2,
                quota_lockout_retirement={
                    "account_id": "example",
                    "window_id": "weekly",
                    "published_at": 1_999_001,
                },
                **changes,
            )
        )


@pytest.mark.parametrize(
    "published_at",
    [0, -1, float("nan"), float("inf"), True, "1999001", pytest.param(10**400, id="overflow")],
)
def test_v2_lockout_retirement_requires_a_positive_finite_publication_time(published_at):
    with pytest.raises(ValidationError):
        UsageReportV2.model_validate(
            _report(
                schema_version=2,
                quota_lockout_retirement={
                    "account_id": "example",
                    "window_id": "weekly",
                    "published_at": published_at,
                },
            )
        )


def test_report_drops_unknown_fields_at_every_level():
    report = UsageReport.model_validate(
        _report(
            future_top_level={"ignored": True},
            windows=[_window(future_window="ignored")],
            activity=[
                {
                    "hour": 1_998_000,
                    "requests": 2,
                    "future_activity": "ignored",
                }
            ],
            models=[{"id": "model", "future_model": "ignored"}],
        )
    )

    stored = report.stored()
    assert "future_top_level" not in stored
    assert "future_window" not in stored["windows"][0]
    assert "future_activity" not in stored["activity"][0]
    assert "future_model" not in stored["models"][0]


@pytest.mark.parametrize(
    "body",
    [
        _report(windows=[_window("same"), _window("same")]),
        _report(pinned_window="missing"),
        _report(windows=[_window(percent_used=None, used_value=None)]),
        _report(windows=[_window(percent_used=None, used_value=None, limit_value=10)]),
        _report(schema_version=3),
    ],
)
def test_report_rejects_ambiguous_or_unsupported_windows(body):
    with pytest.raises(ValidationError):
        UsageReport.model_validate(body)


def test_value_window_does_not_need_a_percentage_or_duration():
    window = UsageWindow.model_validate(
        {"id": "spend", "used_value": 41, "limit_value": 100, "unit": "USD"}
    )
    assert window.percent_used is None
    assert window.window_minutes is None
    assert window.used_value == 41


def test_period_prefers_weekly_then_monthly_then_rolling():
    now = 1_900_000
    weekly = UsageWindow.model_validate(_window(resets_at=now + 3 * 86400))
    assert period_of([weekly], now).start == now - 4 * 86400
    assert period_of([weekly], now).days == 7

    monthly = UsageWindow.model_validate(
        _window("month", kind="monthly", window_minutes=43_200, resets_at=now + 10 * 86400)
    )
    assert period_of([monthly], now).start == now - 20 * 86400
    assert period_of([], now).rolling is True
    assert period_of([], now).start == now - 30 * 86400


def test_past_reset_starts_the_new_period_at_the_old_reset():
    now = 2_000_000
    window = UsageWindow.model_validate(_window(resets_at=now - 60))
    assert period_of([window], now).start == now - 60


def test_reset_mark_distinguishes_move_natural_roll_and_jitter():
    length = 7 * 86400
    first = next_mark(None, 1_000_000, length)
    assert first == {"start": 1_000_000, "moved_from": None}
    assert next_mark(first, 1_000_600, length) == first
    assert next_mark(first, 1_100_000, length) == {
        "start": 1_100_000,
        "moved_from": 1_000_000,
    }
    assert next_mark(first, 1_000_000 + length + 60, length) == {
        "start": 1_000_000 + length + 60,
        "moved_from": None,
    }


def test_v2_accepts_sections_without_windows_and_keeps_unknown_figures_absent():
    report = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": 1_999_000,
            "activity": [{"hour": 1_998_000, "requests": 3}],
        }
    )
    assert "windows" not in report.model_fields_set
    assert report.activity[0].tokens is None


def test_v2_balance_window_and_model_prices():
    report = UsageReportV2.model_validate(
        _report(
            schema_version=2,
            source_type="subscription",
            source="cron",
            windows=[_window(kind="term", unit="quota units", note="refund held")],
            balances=[{"id": "wallet", "remaining": -2, "unit": "CNY", "usd_per_unit": 0.14}],
            models=[{"id": "m", "cache_read_input_token_cost": 0.000001}],
        )
    )
    assert report.balances[0].remaining == -2
    assert report.models[0].cache_read_input_token_cost == 0.000001
    assert report.stored()["source"] == "cron"


def test_v2_version_is_explicit_so_legacy_requests_match_one_schema():
    schema = UsageReportV2.model_json_schema()
    assert "schema_version" in schema["required"]
    with pytest.raises(ValidationError):
        UsageReportV2.model_validate({"observed_at": 1_999_000, "windows": [_window()]})


@pytest.mark.parametrize("extra", [{}, {"coverage": "complete"}])
def test_v2_figureless_entries_require_partial(extra):
    with pytest.raises(ValidationError, match="partial"):
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": 1_999_000,
                "activity": [{"hour": 1_998_000, **extra}],
            }
        )
    removed = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": 1_999_000,
            "activity": [{"hour": 1_998_000, "removed": True}],
        }
    )
    assert removed.activity[0].removed is True


def test_v2_account_group_and_route_claim_validation():
    from omnigent.usage.contract import AccountGroupSection, GroupMember, RouteClaim

    report = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": 1_999_000,
            "display_name": "Antigravity · Gemini",
            "source": "ag-router",
            "account_group": {
                "bucket": "gemini",
                "pick": "gw-a",
                "members": [
                    {"account_id": "gw-a", "label": "acc-a", "available": True},
                    {
                        "account_id": "gw-b",
                        "label": "acc-b",
                        "available": False,
                        "available_at": 1_999_600,
                    },
                ],
            },
            "route": {
                "product": "antigravity",
                "launcher": True,
                "host_id": "host-tmb",
                "models": ["gemini-"],
                "limit_codes": [],
                "default_hold_s": 600,
            },
        }
    )
    assert isinstance(report.account_group, AccountGroupSection)
    assert report.account_group.pick == "gw-a"
    assert isinstance(report.route, RouteClaim)
    assert report.route.launcher is True

    # Null clear keeps the keys in model_fields_set.
    cleared = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": 1_999_100,
            "account_group": None,
            "route": None,
        }
    )
    assert {"account_group", "route"} <= cleared.model_fields_set
    assert cleared.account_group is None and cleared.route is None

    # Member must set exactly one of account_id or inline_id.
    with pytest.raises(ValidationError):
        GroupMember.model_validate({"label": "neither"})
    with pytest.raises(ValidationError):
        GroupMember.model_validate({"account_id": "a", "inline_id": "b"})

    # Inline members allow at most 4 windows.
    with pytest.raises(ValidationError):
        GroupMember.model_validate(
            {"inline_id": "in-1", "windows": [_window(f"w{i}") for i in range(5)]}
        )

    # Duplicate members, pick outside members, or >16 members fail.
    with pytest.raises(ValidationError):
        AccountGroupSection.model_validate(
            {"members": [{"account_id": "dup"}, {"account_id": "dup"}]}
        )
    with pytest.raises(ValidationError):
        AccountGroupSection.model_validate(
            {"pick": "missing", "members": [{"account_id": "only"}]}
        )
    with pytest.raises(ValidationError):
        AccountGroupSection.model_validate(
            {"members": [{"account_id": f"m-{i}"} for i in range(17)]}
        )

    # RouteClaim validates endpoint id format and launcher host_id.
    for bad_ep in ("http://127.0.0.1:8080", "ep-1234", "EP-0123456789ab", "ep-0123456789ag"):
        with pytest.raises(ValidationError):
            RouteClaim.model_validate({"product": "codex", "endpoint": bad_ep})
    with pytest.raises(ValidationError):
        RouteClaim.model_validate({"product": "antigravity", "launcher": True})

    valid_ep = RouteClaim.model_validate({"product": "codex", "endpoint": "ep-0123456789ab"})
    assert valid_ep.endpoint == "ep-0123456789ab"

    # Rejection reports remain status-only.
    with pytest.raises(ValidationError):
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": 1_999_000,
                "quota_source_rejection": {},
                "account_group": None,
            }
        )
    with pytest.raises(ValidationError):
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": 1_999_000,
                "quota_source_rejection": {},
                "route": {"product": "codex", "endpoint": "ep-0123456789ab"},
            }
        )
