"""Pure combine unit tests for account_group_view (Design §7 Scenarios 1-9, 34)."""

from __future__ import annotations

from dataclasses import dataclass

from omnigent.quota_pace import QuotaTiers
from omnigent.usage.account_groups import account_group_view, build_window_views
from omnigent.usage.contract import (
    AccountGroupSection,
    QuotaSourceRejection,
    UsageAccountView,
    UsageWindow,
    UsageWindowView,
)

NOW = 2_000_000.0
DAY = 86400.0


@dataclass(frozen=True)
class _ReserveSpec:
    mode: str
    window: str
    pct: float | None = None
    stop_pct: float | None = None


@dataclass(frozen=True)
class _LimitSpec:
    reserve: _ReserveSpec | None = None


def _member_view(
    account_id: str,
    *,
    state: str = "normal",
    pace_pct: float | None = 40.0,
    remaining_pct: float = 60.0,
    percent_used: float | None = None,
    resets_at: float = NOW + 2 * DAY,
    freshness: str = "fresh",
    window_id: str = "weekly",
    kind: str = "weekly",
    window_minutes: int | None = 10080,
    rejection: QuotaSourceRejection | None = None,
) -> UsageAccountView:
    windows = (
        []
        if state in {"disabled", "unknown"}
        else [
            UsageWindowView(
                id=window_id,
                kind=kind,
                label=window_id,
                percent_used=percent_used,
                remaining_pct=remaining_pct,
                window_minutes=window_minutes,
                resets_at=resets_at,
                time_left_s=max(0.0, resets_at - NOW),
                pace_pct=pace_pct,
                state=state,
            )
        ]
    )
    return UsageAccountView(
        id=account_id,
        kind="account",
        display_name=account_id,
        state=state,
        quota_source_rejection=rejection,
        deciding_window=window_id if windows else None,
        pace_pct=pace_pct if windows else None,
        read_at=NOW if freshness == "fresh" else None,
        age_s=0.0 if freshness == "fresh" else None,
        freshness=freshness,  # type: ignore[arg-type]
        windows=windows,
    )


def test_scenario_1_two_exhausted_one_usable():
    decl = AccountGroupSection.model_validate(
        {"members": [{"account_id": "m1"}, {"account_id": "m2"}, {"account_id": "m3"}]}
    )
    view = account_group_view(
        "grp",
        decl,
        {
            "m1": _member_view("m1", state="exhausted", remaining_pct=0.0, pace_pct=0.0),
            "m2": _member_view("m2", state="exhausted", remaining_pct=0.0, pace_pct=0.0),
            "m3": _member_view("m3", state="normal", remaining_pct=60.0, pace_pct=42.5),
        },
        router_fresh=True,
        member_limits={},
        now=NOW,
    )
    assert view.state == "normal"
    assert view.pace_pct == 42.5
    assert view.group is not None
    assert (view.group.usable, view.group.total) == (1, 3)
    assert view.group.pick == "m3"
    assert view.group.pick_source == "soonest_reset"
    assert view.group.next_available_at is None


def test_scenario_2_pace_follows_fresh_router_pick():
    decl = AccountGroupSection.model_validate(
        {
            "pick": "b",
            "members": [{"account_id": "a"}, {"account_id": "b"}],
        }
    )
    view = account_group_view(
        "grp",
        decl,
        {
            "a": _member_view("a", pace_pct=20.0, remaining_pct=80.0, resets_at=NOW + DAY),
            "b": _member_view(
                "b", state="warn", pace_pct=75.0, remaining_pct=50.0, resets_at=NOW + 4 * DAY
            ),
        },
        router_fresh=True,
        member_limits={},
        now=NOW,
    )
    assert view.state == "warn"
    assert view.pace_pct == 75.0
    assert view.group is not None
    assert view.group.pick == "b"
    assert view.group.pick_source == "router"
    assert view.group.pick_disagrees is False
    by_id = {m.id: m for m in view.group.members}
    assert by_id["b"].is_pick is True
    assert by_id["a"].is_pick is False


def test_scenario_3_stale_pick_falls_back_to_soonest_reset_and_ties():
    decl = AccountGroupSection.model_validate(
        {
            "pick": "c",
            "members": [{"account_id": "c"}, {"account_id": "b"}, {"account_id": "a"}],
        }
    )
    # b and a tie on earliest reset; a has lower used % (higher remaining).
    view = account_group_view(
        "grp",
        decl,
        {
            "a": _member_view("a", pace_pct=15.0, remaining_pct=85.0, resets_at=NOW + DAY),
            "b": _member_view("b", pace_pct=30.0, remaining_pct=60.0, resets_at=NOW + DAY),
            "c": _member_view("c", pace_pct=50.0, remaining_pct=50.0, resets_at=NOW + 3 * DAY),
        },
        router_fresh=False,
        member_limits={},
        now=NOW,
    )
    assert view.group is not None
    assert view.group.pick == "a"
    assert view.group.pick_source == "soonest_reset"
    assert view.group.pick_disagrees is False
    assert view.pace_pct == 15.0

    # Equal reset and used % breaks by member id alphabetically.
    view_tie = account_group_view(
        "grp",
        AccountGroupSection.model_validate(
            {"members": [{"account_id": "z"}, {"account_id": "a"}]}
        ),
        {
            "z": _member_view("z", remaining_pct=50.0, resets_at=NOW + DAY),
            "a": _member_view("a", remaining_pct=50.0, resets_at=NOW + DAY),
        },
        router_fresh=False,
        member_limits={},
        now=NOW,
    )
    assert view_tie.group is not None
    assert view_tie.group.pick == "a"


def test_scenario_4_all_exhausted_keeps_first_recovering_window():
    decl = AccountGroupSection.model_validate(
        {"members": [{"account_id": "m2"}, {"account_id": "m1"}, {"account_id": "m3"}]}
    )
    t1, t2, t3 = NOW + DAY, NOW + 2 * DAY, NOW + 3 * DAY
    view = account_group_view(
        "grp",
        decl,
        {
            "m1": _member_view(
                "m1",
                state="exhausted",
                remaining_pct=0.0,
                pace_pct=0.0,
                resets_at=t1,
                window_id="card",
                window_minutes=None,
            ),
            "m2": _member_view(
                "m2",
                state="exhausted",
                remaining_pct=0.0,
                pace_pct=0.0,
                resets_at=t2,
                window_id="card",
            ),
            "m3": _member_view(
                "m3",
                state="exhausted",
                remaining_pct=0.0,
                pace_pct=0.0,
                resets_at=t3,
                window_id="card",
            ),
        },
        router_fresh=True,
        member_limits={},
        now=NOW,
    )
    assert view.state == "exhausted"
    assert view.pace_pct == 0.0
    assert view.deciding_window == "card"
    assert view.windows[0].resets_at == t1
    assert view.windows[0].window_minutes == 10080
    assert view.windows[0].percent_used == 100.0
    assert view.group is not None
    assert view.group.next_available_at == t1
    assert (view.group.usable, view.group.total) == (0, 3)


def test_scenario_5_exhausted_plus_unread_is_unknown():
    decl = AccountGroupSection.model_validate(
        {"members": [{"account_id": "m1"}, {"account_id": "m2"}, {"account_id": "missing"}]}
    )
    view = account_group_view(
        "grp",
        decl,
        {
            "m1": _member_view("m1", state="exhausted", remaining_pct=0.0, pace_pct=0.0),
            "m2": _member_view("m2", state="exhausted", remaining_pct=0.0, pace_pct=0.0),
        },
        router_fresh=True,
        member_limits={},
        now=NOW,
    )
    assert view.state == "unknown"
    assert view.reason == "members_unread"
    assert view.windows == []
    assert view.group is not None
    assert (view.group.usable, view.group.total) == (0, 3)
    by_id = {m.id: m for m in view.group.members}
    assert by_id["missing"].status == "unread"


def test_scenario_6_router_holds_all_creates_group_window():
    a1, a2, a3 = NOW + 600, NOW + 1200, NOW + 1800
    decl = AccountGroupSection.model_validate(
        {
            "pick": "m2",
            "members": [
                {"account_id": "m2", "available": False, "available_at": a2},
                {"account_id": "m1", "available": False, "available_at": a1},
                {"account_id": "m3", "available": False, "available_at": a3},
            ],
        }
    )
    view = account_group_view(
        "grp",
        decl,
        {
            "m1": _member_view("m1", state="normal", remaining_pct=70.0),
            "m2": _member_view("m2", state="normal", remaining_pct=80.0),
            "m3": _member_view("m3", state="normal", remaining_pct=90.0),
        },
        router_fresh=True,
        member_limits={},
        now=NOW,
    )
    assert view.state == "exhausted"
    assert view.pace_pct is None
    assert view.deciding_window == "group"
    assert len(view.windows) == 1
    assert view.windows[0].id == "group"
    assert view.windows[0].remaining_pct == 0.0
    assert view.windows[0].pace_pct is None
    assert view.windows[0].resets_at == a1
    assert view.group is not None
    assert view.group.next_available_at == a1
    assert view.group.pick_disagrees is True


def test_scenario_7_silent_member_excluded_and_all_disabled():
    decl = AccountGroupSection.model_validate(
        {"members": [{"account_id": "old"}, {"account_id": "u1"}, {"account_id": "u2"}]}
    )
    view = account_group_view(
        "grp",
        decl,
        {
            "old": _member_view("old", state="disabled", freshness="old"),
            "u1": _member_view("u1", state="normal", resets_at=NOW + 2 * DAY),
            "u2": _member_view("u2", state="normal", resets_at=NOW + DAY),
        },
        router_fresh=True,
        member_limits={},
        now=NOW,
    )
    assert view.group is not None
    assert (view.group.usable, view.group.total) == (2, 2)
    by_id = {m.id: m for m in view.group.members}
    assert by_id["old"].status == "disabled"
    assert view.group.pick == "u2"

    all_disabled = account_group_view(
        "grp",
        AccountGroupSection.model_validate({"members": [{"account_id": "old"}]}),
        {"old": _member_view("old", state="disabled", freshness="none")},
        router_fresh=True,
        member_limits={},
        now=NOW,
    )
    assert all_disabled.state == "disabled"
    assert all_disabled.reason == "silent_account"
    assert all_disabled.group is not None
    assert (all_disabled.group.usable, all_disabled.group.total) == (0, 0)


def test_scenario_8_and_9_nested_group_and_member_reserve():
    krill_decl = AccountGroupSection.model_validate(
        {"members": [{"account_id": "gw0"}, {"account_id": "gw1"}]}
    )
    krill_view = account_group_view(
        "krill",
        krill_decl,
        {
            "gw0": _member_view(
                "gw0",
                state="exhausted",
                remaining_pct=0.0,
                pace_pct=0.0,
                resets_at=NOW + DAY,
                window_id="card",
            ),
            "gw1": _member_view(
                "gw1",
                state="normal",
                remaining_pct=3.0,
                pace_pct=97.0,
                resets_at=NOW + 5 * DAY,
                window_id="card",
            ),
        },
        router_fresh=True,
        member_limits={},
        now=NOW,
    )
    cx_decl = AccountGroupSection.model_validate(
        {"pick": "krill", "members": [{"account_id": "codex-pro"}, {"account_id": "krill"}]}
    )
    # Scenario 8: krill usable via gw1's card window
    cx_s8 = account_group_view(
        "cx",
        cx_decl,
        {
            "codex-pro": _member_view(
                "codex-pro",
                state="exhausted",
                remaining_pct=0.0,
                pace_pct=0.0,
                resets_at=NOW + DAY,
            ),
            "krill": krill_view,
        },
        router_fresh=True,
        member_limits={},
        now=NOW,
    )
    assert cx_s8.state == "normal"
    assert cx_s8.deciding_window == "card"
    assert cx_s8.windows[0].remaining_pct == 3.0
    assert cx_s8.group is not None
    assert (cx_s8.group.usable, cx_s8.group.total) == (1, 2)
    assert cx_s8.group.pick == "krill"

    # Scenario 9: krill at 3% held by 4% total reserve -> falls back to codex-pro
    cx_s9 = account_group_view(
        "cx",
        cx_decl,
        {
            "codex-pro": _member_view(
                "codex-pro", state="normal", remaining_pct=55.0, pace_pct=35.0, resets_at=NOW + DAY
            ),
            "krill": krill_view,
        },
        router_fresh=True,
        member_limits={
            "krill": _LimitSpec(reserve=_ReserveSpec(mode="total", window="card", pct=4.0))
        },
        now=NOW,
    )
    assert cx_s9.state == "normal"
    assert cx_s9.group is not None
    assert cx_s9.group.pick == "codex-pro"
    assert cx_s9.group.pick_source == "soonest_reset"
    assert cx_s9.group.pick_disagrees is True
    by_id = {m.id: m for m in cx_s9.group.members}
    assert by_id["krill"].status == "held"
    assert by_id["krill"].pick_disagrees is True


def test_scenario_34_inline_names_only_and_inline_windows_and_rejections():
    decl_names = AccountGroupSection.model_validate(
        {
            "members": [
                {"inline_id": "n1", "label": "Relay A"},
                {"inline_id": "n2", "label": "Relay B"},
                {"inline_id": "n3", "label": "Relay C"},
            ]
        }
    )
    view_names = account_group_view(
        "user-grp",
        decl_names,
        {},
        router_fresh=True,
        member_limits={},
        now=NOW,
        declared_by="user",
    )
    assert view_names.state == "unknown"
    assert view_names.reason == "no_member_reading"
    assert view_names.group is not None
    assert [m.label for m in view_names.group.members] == ["Relay A", "Relay B", "Relay C"]
    assert all(m.kind == "inline" and m.status == "unread" for m in view_names.group.members)
    assert view_names.group.declared_by == "user"

    # Inline member carrying windows classifies from its windows while router is fresh.
    decl_inline_windows = AccountGroupSection.model_validate(
        {
            "pick": "i-un",
            "members": [
                {
                    "inline_id": "i-used",
                    "windows": [
                        {
                            "id": "weekly",
                            "kind": "weekly",
                            "used_value": 25.0,
                            "limit_value": 100.0,
                            "resets_at": NOW + 4 * DAY,
                        }
                    ],
                },
                {"inline_id": "i-un"},
            ],
        }
    )
    # Pick is an unread inline member -> state unknown with pick preserved.
    view_unread_pick = account_group_view(
        "magpie",
        decl_inline_windows,
        {},
        router_fresh=True,
        member_limits={},
        now=NOW,
        tiers=QuotaTiers(),
        declared_by="import",
    )
    assert view_unread_pick.state == "unknown"
    assert view_unread_pick.reason == "no_member_reading"
    assert view_unread_pick.group is not None
    assert view_unread_pick.group.pick == "i-un"
    assert view_unread_pick.group.pick_source == "router"

    # Inline member with read_at=None leaves age_s absent; explicit read_at computes age_s.
    view_inline_usable = account_group_view(
        "magpie",
        AccountGroupSection.model_validate({"members": [decl_inline_windows.members[0]]}),
        {},
        router_fresh=True,
        member_limits={},
        now=NOW,
        declared_by="import",
    )
    assert view_inline_usable.state == "ok"
    assert view_inline_usable.read_at is None
    assert view_inline_usable.age_s is None
    assert view_inline_usable.windows[0].remaining_pct == 75.0
    assert view_inline_usable.windows[0].window_minutes == 10080

    view_inline_timed = account_group_view(
        "magpie",
        AccountGroupSection.model_validate({"members": [decl_inline_windows.members[0]]}),
        {},
        router_fresh=True,
        member_limits={},
        now=NOW,
        read_at=NOW - 120,
        declared_by="import",
    )
    assert view_inline_timed.read_at == NOW - 120
    assert view_inline_timed.age_s == 120.0

    # Source-rejected account member classifies unread.
    rejected_view = account_group_view(
        "grp-rej",
        AccountGroupSection.model_validate({"members": [{"account_id": "bad"}]}),
        {
            "bad": _member_view(
                "bad",
                rejection=QuotaSourceRejection(status="rejected", reason="bad source"),
            )
        },
        router_fresh=True,
        member_limits={},
        now=NOW,
    )
    assert rejected_view.state == "unknown"
    assert rejected_view.reason == "no_member_reading"


def test_s4_combined_blockers_short_window_daily_reserve_and_timed_windows():
    t1, t2, t3 = NOW + 600, NOW + 2 * DAY, NOW + 3 * DAY
    decl = AccountGroupSection.model_validate(
        {
            "members": [
                {"account_id": "m_unknown", "available": False},
                {"account_id": "m_both", "available": False, "available_at": t1},
                {"account_id": "m_early"},
            ]
        }
    )
    view = account_group_view(
        "grp",
        decl,
        {
            "m_unknown": _member_view("m_unknown", state="ok", remaining_pct=80.0, resets_at=t3),
            "m_both": _member_view(
                "m_both", state="exhausted", remaining_pct=0.0, pace_pct=0.0, resets_at=t3
            ),
            "m_early": _member_view(
                "m_early", state="exhausted", remaining_pct=0.0, pace_pct=0.0, resets_at=t2
            ),
        },
        router_fresh=True,
        member_limits={},
        now=NOW,
    )
    by_id = {m.id: m for m in view.group.members}  # type: ignore[union-attr]
    assert by_id["m_unknown"].status == "held"
    assert by_id["m_unknown"].available_at is None
    assert by_id["m_both"].available_at == t3
    assert view.group is not None
    assert view.group.next_available_at == t2
    assert view.windows[0].resets_at == t2

    # Short 5h window (< 24h) is ignored by daily reserves.
    short_decl = AccountGroupSection.model_validate({"members": [{"account_id": "short"}]})
    short_member = {
        "short": _member_view(
            "short",
            state="ok",
            remaining_pct=3.0,
            resets_at=NOW + 1800,
            window_id="5h",
            kind="session",
            window_minutes=300,
        )
    }
    short_daily = account_group_view(
        "grp-short",
        short_decl,
        short_member,
        router_fresh=True,
        member_limits={
            "short": _LimitSpec(reserve=_ReserveSpec(mode="daily", window="5h", pct=4.0))
        },
        now=NOW,
    )
    assert short_daily.group is not None
    assert short_daily.group.usable == 1
    short_total = account_group_view(
        "grp-short",
        short_decl,
        short_member,
        router_fresh=True,
        member_limits={
            "short": _LimitSpec(reserve=_ReserveSpec(mode="total", window="5h", pct=4.0))
        },
        now=NOW,
    )
    assert short_total.group is not None
    assert short_total.group.usable == 0

    # build_window_views sets _read_at and _is_fresh for timed windows.
    views, _ = build_window_views(
        [UsageWindow(id="5h", kind="session", percent_used=100.0, resets_at=NOW + 300)],
        True,
        NOW,
        QuotaTiers(),
        None,
        fresh_window_ids=set(),
        window_timestamps={"5h": NOW - 1000},
        timed_window_ids={"5h"},
    )
    assert views[0]._read_at == NOW - 1000
    assert views[0]._is_fresh is False


def test_group_timed_hold_expiry_nested_recovery_and_overage_clamp():
    from omnigent.usage.contract import GroupView

    # 1. Expired timed hold reevaluates the member's readable quota window.
    expired_hold_decl = AccountGroupSection.model_validate(
        {"members": [{"account_id": "acc-1", "available": False, "available_at": NOW - 5}]}
    )
    ready_member = {
        "acc-1": _member_view(
            "acc-1",
            window_id="5h",
            kind="session",
            window_minutes=300,
            remaining_pct=80.0,
            resets_at=NOW + 1800,
            state="normal",
        )
    }
    resumed = account_group_view(
        "grp-expired", expired_hold_decl, ready_member, router_fresh=True, now=NOW
    )
    assert resumed.group is not None
    assert resumed.group.usable == 1
    assert resumed.group.members[0].status == "available"
    assert resumed.state == "normal"

    # 2. Nested child group uses next_available_at for recovery while keeping display resets_at.
    child_view = UsageAccountView(
        id="child-grp",
        kind="account",
        display_name="child-grp",
        state="exhausted",
        freshness="fresh",
        deciding_window="5h",
        windows=[
            UsageWindowView(
                id="5h",
                kind="session",
                percent_used=100.0,
                remaining_pct=0.0,
                resets_at=NOW + 100,
                state="exhausted",
            )
        ],
        group=GroupView(
            declared_by="router",
            usable=0,
            total=1,
            next_available_at=NOW + 300,
        ),
    )
    parent = account_group_view(
        "parent-grp",
        AccountGroupSection.model_validate({"members": [{"account_id": "child-grp"}]}),
        {"child-grp": child_view},
        router_fresh=True,
        now=NOW,
    )
    assert parent.group is not None
    assert parent.group.next_available_at == NOW + 300
    assert parent.group.members[0].resets_at == NOW + 100
    assert parent.group.members[0].available_at == NOW + 300

    # 2b. Nested child held indefinitely keeps parent recovery unset despite child display reset.
    held_child = UsageAccountView(
        id="held-child",
        kind="account",
        display_name="held-child",
        state="exhausted",
        freshness="fresh",
        deciding_window="5h",
        windows=[
            UsageWindowView(
                id="5h",
                kind="session",
                percent_used=100.0,
                remaining_pct=0.0,
                resets_at=NOW + 100,
                state="exhausted",
            )
        ],
        group=GroupView(
            declared_by="router",
            usable=0,
            total=1,
            next_available_at=None,
        ),
    )
    indefinite_parent = account_group_view(
        "indef-parent",
        AccountGroupSection.model_validate({"members": [{"account_id": "held-child"}]}),
        {"held-child": held_child},
        router_fresh=True,
        now=NOW,
    )
    assert indefinite_parent.group is not None
    assert indefinite_parent.group.next_available_at is None
    assert indefinite_parent.group.members[0].available_at is None
    assert indefinite_parent.group.members[0].resets_at == NOW + 100

    # 3. Over-100% Krill projects clamped remaining_pct=0.0 / percent_used=100.0 in group views
    # while keeping standalone build_window_views at -20% and raw amounts intact.
    over_views, _ = build_window_views(
        [
            UsageWindow(
                id="monthly",
                kind="monthly",
                used_value=120.0,
                limit_value=100.0,
                unit="USD",
                resets_at=NOW + 86400,
            )
        ],
        True,
        NOW,
        QuotaTiers(),
        None,
    )
    assert over_views[0].remaining_pct == -20.0
    assert over_views[0].used_value == 120.0
    assert over_views[0].limit_value == 100.0
    over_member = {
        "krill-card": UsageAccountView(
            id="krill-card",
            kind="account",
            display_name="krill-card",
            state="exhausted",
            freshness="fresh",
            deciding_window="monthly",
            windows=over_views,
        )
    }
    over_group = account_group_view(
        "krill-grp",
        AccountGroupSection.model_validate({"members": [{"account_id": "krill-card"}]}),
        over_member,
        router_fresh=True,
        now=NOW,
    )
    assert over_group.windows[0].remaining_pct == 0.0
    assert over_group.windows[0].percent_used == 100.0
    assert over_group.windows[0].used_value == 120.0
    assert over_group.windows[0].limit_value == 100.0
