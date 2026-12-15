"""Pure account-group view combine logic and shared window evaluation helpers."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from omnigent.quota_pace import AgentQuota, QuotaTiers, Window, agent_quota
from omnigent.usage.contract import (
    AccountGroupSection,
    GroupMember,
    GroupMemberView,
    GroupView,
    UsageAccountView,
    UsageWindow,
    UsageWindowView,
)

# Nominal lengths for named periods a source reports without window_minutes.
KIND_MINUTES = {"daily": 1440, "weekly": 10080, "weekly_model": 10080, "monthly": 43200}

MemberStatus = Literal["available", "exhausted", "held", "unread", "disabled"]


def _window_duration_inputs(
    percent_used: float | None,
    used_value: float | None,
    limit_value: float | None,
    window_minutes: int | None,
    kind: str,
    resets_at: float | None,
    now: float,
) -> tuple[float | None, float]:
    used = percent_used
    if used is None and used_value is not None and limit_value:
        used = max(0.0, min(100.0, used_value / limit_value * 100))
    minutes = window_minutes or KIND_MINUTES.get(kind)
    if minutes:
        return used, float(minutes) * 60
    if used is not None and used >= 100 and resets_at is not None:
        return used, max(1.0, float(resets_at) - now)
    return used, 0.0


def quota_window_inputs(window: UsageWindow, now: float) -> tuple[float | None, float]:
    """Return used percentage and period duration in seconds for pace calculation."""
    return _window_duration_inputs(
        window.percent_used,
        window.used_value,
        window.limit_value,
        window.window_minutes,
        window.kind,
        window.resets_at,
        now,
    )


def model_matches(target_model: str, prefix: str) -> bool:
    """Return whether normalized *target_model* matches *prefix* or a trailing token."""
    norm_prefix = prefix.strip().lower()
    if not norm_prefix:
        return False
    return (
        target_model == norm_prefix
        or target_model.startswith(norm_prefix)
        or target_model.endswith((f"-{norm_prefix}", f"_{norm_prefix}"))
    )


def _period_matches(window: UsageWindowView, period: str) -> bool:
    needle = period.strip()
    if not needle:
        return False
    return (
        window.id == needle
        or window.id.partition(" (")[0] == needle
        or (window.label or "").partition(" (")[0] == needle
    )


def windows_for_model(
    windows: Sequence[UsageWindowView],
    model: str | None,
    *,
    period: str | None = None,
) -> tuple[list[UsageWindowView], bool]:
    """Filter *windows* for *model*/*period* while always preserving shared hard limits."""
    source_had_any = bool(windows)
    if not source_had_any:
        return [], False
    from omnigent.models.model_override import canonical_model_spelling

    target_model = ""
    if model:
        _, sep, remainder = model.strip().partition("/")
        raw_model = remainder if sep and remainder else model.strip()
        target_model = canonical_model_spelling(raw_model).lower()
    filtered = [
        w
        for w in windows
        if (w.models and target_model and any(model_matches(target_model, p) for p in w.models))
        or (not w.models and w.kind != "weekly_model")
        or (period is not None and _period_matches(w, period))
    ]
    return filtered, True


def _recompute_filtered_quota(
    windows: Sequence[UsageWindowView],
    *,
    fresh: bool,
    now: float,
    tiers: QuotaTiers,
    deciding: str | None,
) -> tuple[str, str | None, float | None]:
    if not fresh:
        return "unknown", deciding, None
    quota_windows = [
        Window(
            w.id,
            *_window_duration_inputs(
                w.percent_used,
                w.used_value,
                w.limit_value,
                w.window_minutes,
                w.kind,
                w.resets_at,
                now,
            ),
            w.resets_at,
            w._read_at or now,
        )
        for w in windows
        if w._is_fresh is not False
    ]
    effective_deciding = (
        deciding
        if deciding is not None
        and any(w.id == deciding or w.id.partition(" (")[0] == deciding for w in windows)
        else None
    )
    quota = agent_quota(quota_windows, tiers, now, deciding_period=effective_deciding)
    return quota.state, quota.deciding_window, quota.pace_pct


def build_window_views(
    windows: Sequence[UsageWindow],
    fresh: bool,
    now: float,
    tiers: QuotaTiers,
    deciding: str | None,
    *,
    fresh_window_ids: set[str] | None = None,
    window_timestamps: Mapping[str, float] | None = None,
    timed_window_ids: set[str] | None = None,
) -> tuple[list[UsageWindowView], AgentQuota]:
    """Evaluate UsageWindow rows into UsageWindowView models and overall AgentQuota."""
    timed_ids = timed_window_ids or set()
    timestamps = window_timestamps or {}
    if fresh_window_ids is None:
        fresh_ids = {window.id for window in windows} if fresh else set()
    else:
        fresh_ids = fresh_window_ids if fresh else set()

    quota_windows = [
        Window(
            window.id,
            *quota_window_inputs(window, now),
            window.resets_at,
            timestamps.get(window.id) or now,
        )
        for window in windows
        if window.id not in timed_ids or window.id in fresh_ids
    ]
    quota = agent_quota(quota_windows, tiers, now, deciding_period=deciding)
    by_id = {window.label: window for window in quota.windows}
    views: list[UsageWindowView] = []
    for window in windows:
        reset = float(window.resets_at) if window.resets_at is not None else None
        past_reset = reset is not None and reset <= now
        window_fresh = window.id in fresh_ids
        pace = by_id.get(window.id) if window_fresh and not past_reset else None
        percent = None if past_reset else window.percent_used
        remaining = 100 - percent if percent is not None else None
        if (
            not past_reset
            and remaining is None
            and window.used_value is not None
            and window.limit_value is not None
            and window.limit_value > 0
        ):
            remaining = 100 * (window.limit_value - window.used_value) / window.limit_value
        time_left = max(0.0, reset - now) if reset is not None and not past_reset else None
        elapsed = (
            max(0.0, min(100.0, 100 - 100 * time_left / (window.window_minutes * 60)))
            if window.window_minutes and time_left is not None
            else None
        )
        ahead = None
        if pace is not None and remaining is not None and window.window_minutes and time_left:
            ahead = remaining - 100 * time_left / (window.window_minutes * 60)
        state = (
            "past_reset"
            if past_reset
            else pace.state
            if pace
            else "stale"
            if not window_fresh
            else "unknown"
        )
        views.append(
            UsageWindowView(
                id=window.id,
                kind=window.kind,
                label=window.label,
                group=window.group,
                percent_used=percent,
                remaining_pct=remaining,
                window_minutes=window.window_minutes,
                resets_at=reset,
                time_left_s=time_left,
                elapsed_pct=elapsed,
                pace_pct=pace.pace_pct if pace else None,
                state=state,
                ahead_pts=ahead,
                used_value=None if past_reset else window.used_value,
                limit_value=None if past_reset else window.limit_value,
                unit=window.unit,
                note=window.note,
                models=list(window.models) if window.models else None,
                past_reset=past_reset,
            )
        )
        if window.id in timed_ids:
            views[-1]._read_at = timestamps.get(window.id)
            views[-1]._is_fresh = window_fresh
    return views, quota


@dataclass
class _EvaluatedMember:
    entry: GroupMemberView
    windows: list[UsageWindowView]
    state: str | None
    deciding_window: str | None
    pace_pct: float | None
    read_at: float | None
    has_exhausted_window: bool
    deciding_ref: UsageWindowView | None
    account_view: UsageAccountView | None = None


def _normalize_windows(
    windows: Sequence[UsageWindowView], deciding_id: str | None
) -> list[UsageWindowView]:
    ordered = sorted(
        windows,
        key=lambda window: 0 if deciding_id is not None and window.id == deciding_id else 1,
    )
    normalized: list[UsageWindowView] = []
    for window in ordered:
        updates: dict[str, Any] = {}
        if window.window_minutes is None and window.kind in KIND_MINUTES:
            updates["window_minutes"] = KIND_MINUTES[window.kind]
        if window.remaining_pct is not None and not window.past_reset:
            clamped_remaining = max(0.0, min(100.0, float(window.remaining_pct)))
            if window.remaining_pct < 0 or window.remaining_pct > 100:
                updates["remaining_pct"] = clamped_remaining
            if window.percent_used is None:
                updates["percent_used"] = max(0.0, min(100.0, 100.0 - clamped_remaining))
        normalized.append(window.model_copy(update=updates) if updates else window)
    return normalized


def _deciding_window(
    windows: Sequence[UsageWindowView], deciding_id: str | None
) -> UsageWindowView | None:
    if deciding_id is not None:
        matched = next((w for w in windows if w.id == deciding_id), None)
        if matched is not None:
            return matched
    return next((w for w in windows if not w.past_reset), None)


def _reserve_held_until(
    windows: Sequence[UsageWindowView], limit: Any, now: float
) -> tuple[bool, float | None]:
    reserve = getattr(limit, "reserve", None)
    if reserve is None:
        return False, None
    window = next(
        (
            item
            for item in windows
            if item.id == reserve.window and not item.past_reset and item.remaining_pct is not None
        ),
        None,
    )
    if window is None or window.remaining_pct is None:
        return False, None
    if window.resets_at is not None and window.resets_at <= now:
        return False, None
    effective_minutes = (
        window.window_minutes
        if window.window_minutes is not None
        else KIND_MINUTES.get(window.kind, 0)
    )
    if reserve.mode != "total" and (window.resets_at is None or effective_minutes < 1440):
        return False, None
    floor_pct = reserve.stop_pct if reserve.pct is None else reserve.pct
    if floor_pct is None:
        return False, None
    resets_at = window.resets_at
    needed = (
        float(floor_pct)
        if reserve.mode == "total"
        else float(floor_pct) * math.ceil(max(0.0, (resets_at or now) - now) / 86400)
    )
    if window.remaining_pct > needed:
        return False, None
    clears = resets_at
    if clears is not None and reserve.mode == "daily" and floor_pct > 0:
        clears = min(
            clears,
            max(now, clears - (math.ceil(window.remaining_pct / float(floor_pct)) - 1) * 86400),
        )
    return True, clears


def _available_sort_key(member: _EvaluatedMember) -> tuple[float, float, str]:
    reset = member.entry.resets_at
    remaining = member.entry.remaining_pct
    if remaining is not None:
        used_pct = max(0.0, 100.0 - remaining)
    elif member.deciding_ref is not None and member.deciding_ref.percent_used is not None:
        used_pct = float(member.deciding_ref.percent_used)
    else:
        used_pct = float("inf")
    return (
        reset if reset is not None else float("inf"),
        used_pct,
        member.entry.id,
    )


def _evaluate_member(
    member: GroupMember,
    members: Mapping[str, UsageAccountView],
    *,
    router_fresh: bool,
    member_limits: Mapping[str, Any],
    tiers: QuotaTiers,
    now: float,
    declaration_read_at: float | None = None,
    model: str | None = None,
    period: str | None = None,
) -> _EvaluatedMember:
    member_id = member.member_id
    is_inline = member.inline_id is not None
    kind: Literal["account", "inline"] = "inline" if is_inline else "account"
    advisory = member.advisory if router_fresh else None
    router_held = (
        router_fresh
        and member.available is False
        and (member.available_at is None or member.available_at > now)
    )

    account_view: UsageAccountView | None = None
    windows: list[UsageWindowView] = []
    member_state: str | None = None
    deciding_id: str | None = None
    pace_pct: float | None = None
    read_at: float | None = None
    readable = False

    if is_inline:
        label = member.label or member_id
        if member.windows:
            window_timestamps = (
                {w.id: declaration_read_at for w in member.windows}
                if declaration_read_at is not None
                else None
            )
            windows, quota = build_window_views(
                member.windows,
                router_fresh,
                now,
                tiers,
                None,
                window_timestamps=window_timestamps,
            )
            if model is not None or period is not None:
                windows, source_has_windows = windows_for_model(windows, model, period=period)
                if source_has_windows and not windows:
                    member_state = "unknown"
                    deciding_id = None
                    pace_pct = None
                else:
                    member_state, deciding_id, pace_pct = _recompute_filtered_quota(
                        windows,
                        fresh=router_fresh,
                        now=now,
                        tiers=tiers,
                        deciding=None,
                    )
            else:
                member_state = quota.state if router_fresh else "unknown"
                deciding_id = quota.deciding_window if router_fresh else None
                pace_pct = quota.pace_pct if router_fresh else None
            read_at = declaration_read_at
            readable = router_fresh and member_state != "unknown"
        else:
            member_state = "unknown"
    else:
        account_view = members.get(member_id)
        if account_view is None:
            label = member.label or member_id
        else:
            label = member.label or account_view.display_name or member_id
            raw_windows = list(account_view.windows)
            deciding_id = account_view.deciding_window
            read_at = account_view.read_at
            if account_view.state == "disabled":
                entry = GroupMemberView(
                    id=member_id,
                    kind=kind,
                    label=label,
                    status="disabled",
                    state="disabled",
                    advisory=advisory,
                    windows=raw_windows,
                )
                return _EvaluatedMember(
                    entry=entry,
                    windows=raw_windows,
                    state="disabled",
                    deciding_window=deciding_id,
                    pace_pct=account_view.pace_pct,
                    read_at=read_at,
                    has_exhausted_window=False,
                    deciding_ref=None,
                    account_view=account_view,
                )
            if model is not None or period is not None:
                windows, source_has_windows = windows_for_model(raw_windows, model, period=period)
                if source_has_windows and not windows:
                    member_state = "unknown"
                    deciding_id = None
                    pace_pct = None
                else:
                    member_state, deciding_id, pace_pct = _recompute_filtered_quota(
                        windows,
                        fresh=account_view.freshness == "fresh" and bool(windows),
                        now=now,
                        tiers=tiers,
                        deciding=deciding_id,
                    )
                    if (
                        not windows
                        and account_view.state == "exhausted"
                        and not source_has_windows
                    ):
                        member_state = "exhausted"
            else:
                windows = raw_windows
                member_state = account_view.state
                pace_pct = account_view.pace_pct
            readable = (
                account_view.quota_source_rejection is None
                and account_view.freshness == "fresh"
                and member_state != "unknown"
            )

    deciding_ref = _deciding_window(windows, deciding_id) if readable else None
    resets_at = deciding_ref.resets_at if deciding_ref is not None else None
    child_group_recovery = (
        account_view.group.next_available_at
        if account_view is not None and account_view.group is not None
        else None
    )
    if resets_at is None and child_group_recovery is not None:
        resets_at = child_group_recovery
    recovery_resets_at = (
        child_group_recovery
        if account_view is not None and account_view.group is not None
        else resets_at
    )
    remaining_pct = deciding_ref.remaining_pct if deciding_ref is not None else None
    has_exhausted_window = (
        readable
        and member_state == "exhausted"
        and deciding_ref is not None
        and (
            deciding_ref.resets_at is not None
            or (deciding_ref.remaining_pct is not None and deciding_ref.remaining_pct <= 0)
        )
    )

    reserve_held, reserve_until = (
        _reserve_held_until(windows, member_limits.get(member_id), now)
        if readable
        else (False, None)
    )
    blocker_times: list[float | None] = []
    if router_held:
        blocker_times.append(member.available_at)
    if readable and member_state == "exhausted":
        blocker_times.append(recovery_resets_at)
    if reserve_held:
        blocker_times.append(reserve_until)

    available_at: float | None = None
    if not readable:
        status: MemberStatus = "held" if router_held else "unread"
        if router_held:
            available_at = member.available_at
    elif router_held or reserve_held:
        status = "held"
        known_times = [ts for ts in blocker_times if ts is not None]
        if len(known_times) == len(blocker_times) and known_times:
            available_at = max(known_times)
    elif member_state == "exhausted":
        status = "exhausted"
        available_at = recovery_resets_at
    else:
        status = "available"

    entry = GroupMemberView(
        id=member_id,
        kind=kind,
        label=label,
        status=status,
        available_at=available_at,
        state=member_state,
        pace_pct=pace_pct,
        deciding_window=deciding_id,
        resets_at=resets_at,
        remaining_pct=remaining_pct,
        advisory=advisory,
        windows=windows if readable else [],
    )
    return _EvaluatedMember(
        entry=entry,
        windows=windows,
        state=member_state,
        deciding_window=deciding_id,
        pace_pct=pace_pct,
        read_at=read_at,
        has_exhausted_window=has_exhausted_window,
        deciding_ref=deciding_ref,
        account_view=account_view,
    )


def account_group_view(
    group_id: str,
    declaration: AccountGroupSection,
    members: Mapping[str, UsageAccountView],
    *,
    router_fresh: bool,
    member_limits: Mapping[str, Any] = (),  # type: ignore[assignment]
    now: float,
    tiers: QuotaTiers | None = None,
    display_name: str | None = None,
    product: str | None = None,
    read_at: float | None = None,
    source: str | None = None,
    declared_by: Literal["router", "user", "import"] = "router",
    model: str | None = None,
    candidate_period: str | None = None,
) -> UsageAccountView:
    """Combine declared member account views into one authoritative UsageAccountView."""
    resolved_limits: Mapping[str, Any] = (
        member_limits if isinstance(member_limits, Mapping) else {}
    )
    resolved_tiers = tiers or QuotaTiers()
    evaluated = [
        _evaluate_member(
            member,
            members,
            router_fresh=router_fresh,
            member_limits=resolved_limits,
            tiers=resolved_tiers,
            now=now,
            declaration_read_at=read_at,
            model=model,
            period=candidate_period,
        )
        for member in declaration.members
    ]
    counted = [item for item in evaluated if item.entry.status != "disabled"]
    total = len(counted)
    usable = sum(1 for item in counted if item.entry.status == "available")

    by_id = {item.entry.id: item for item in evaluated}
    pick_disagrees = False
    fresh_pick = by_id.get(declaration.pick) if router_fresh and declaration.pick else None
    if fresh_pick is not None and fresh_pick.entry.status in {"exhausted", "held", "disabled"}:
        fresh_pick.entry.pick_disagrees = True
        pick_disagrees = True

    deciding: _EvaluatedMember | None = None
    pick_source: Literal["router", "soonest_reset"] | None = None
    if fresh_pick is not None and fresh_pick.entry.status in {"available", "unread"}:
        deciding = fresh_pick
        pick_source = "router"
    else:
        available_counted = [item for item in counted if item.entry.status == "available"]
        if available_counted:
            deciding = min(available_counted, key=_available_sort_key)
            pick_source = "soonest_reset"

    if deciding is not None:
        deciding.entry.is_pick = True

    next_available_at = (
        None
        if usable > 0
        else min(
            (
                item.entry.available_at
                for item in counted
                if item.entry.status in {"held", "exhausted"}
                and item.entry.available_at is not None
            ),
            default=None,
        )
    )

    group_summary = GroupView(
        bucket=declaration.bucket,
        total=total,
        usable=usable,
        pick=deciding.entry.id if deciding is not None else None,
        pick_source=pick_source,
        pick_disagrees=pick_disagrees,
        next_available_at=next_available_at,
        declared_by=declared_by,
        source=source,
        members=[item.entry for item in evaluated],
    )

    resolved_name = display_name or group_id
    if not counted:
        return UsageAccountView(
            id=group_id,
            kind="account",
            display_name=resolved_name,
            product=product,
            state="disabled",
            reason="silent_account",
            read_at=read_at,
            age_s=max(0.0, now - read_at) if read_at is not None else None,
            freshness="old" if read_at is not None else "none",
            source=source,
            group=group_summary,
        )

    if all(item.entry.status == "unread" for item in counted) or (
        deciding is not None and deciding.entry.status == "unread"
    ):
        return UsageAccountView(
            id=group_id,
            kind="account",
            display_name=resolved_name,
            product=product,
            state="unknown",
            reason="no_member_reading",
            read_at=read_at,
            age_s=max(0.0, now - read_at) if read_at is not None else None,
            freshness="old" if read_at is not None else "none",
            source=source,
            group=group_summary,
        )

    if deciding is not None:
        deciding_read_at = deciding.read_at if deciding.read_at is not None else read_at
        return UsageAccountView(
            id=group_id,
            kind="account",
            display_name=resolved_name,
            product=product,
            state=deciding.state or "ok",
            deciding_window=deciding.deciding_window,
            pace_pct=deciding.pace_pct,
            read_at=deciding_read_at,
            age_s=max(0.0, now - deciding_read_at) if deciding_read_at is not None else None,
            freshness="fresh",
            period=deciding.account_view.period if deciding.account_view is not None else None,
            windows=_normalize_windows(deciding.windows, deciding.deciding_window),
            source=source,
            group=group_summary,
        )

    if all(item.entry.status in {"held", "exhausted"} for item in counted):
        first_recover = min(
            counted,
            key=lambda item: (
                item.entry.available_at if item.entry.available_at is not None else float("inf"),
                not item.has_exhausted_window,
                item.entry.id,
            ),
        )
        if first_recover.has_exhausted_window and first_recover.deciding_ref is not None:
            windows = _normalize_windows(first_recover.windows, first_recover.deciding_window)
            deciding_name = first_recover.deciding_window
            pace = first_recover.pace_pct
            eff_read_at = first_recover.read_at if first_recover.read_at is not None else read_at
            period = (
                first_recover.account_view.period
                if first_recover.account_view is not None
                else None
            )
        else:
            reset = first_recover.entry.available_at
            windows = [
                UsageWindowView(
                    id="group",
                    kind="other",
                    label="group",
                    percent_used=100.0,
                    remaining_pct=0.0,
                    resets_at=reset,
                    time_left_s=max(0.0, reset - now) if reset is not None else None,
                    pace_pct=None,
                    state="exhausted",
                )
            ]
            deciding_name = "group"
            pace = None
            eff_read_at = read_at
            period = None
        return UsageAccountView(
            id=group_id,
            kind="account",
            display_name=resolved_name,
            product=product,
            state="exhausted",
            deciding_window=deciding_name,
            pace_pct=pace,
            read_at=eff_read_at,
            age_s=max(0.0, now - eff_read_at) if eff_read_at is not None else None,
            freshness="fresh",
            period=period,
            windows=windows,
            source=source,
            group=group_summary,
        )

    return UsageAccountView(
        id=group_id,
        kind="account",
        display_name=resolved_name,
        product=product,
        state="unknown",
        reason="members_unread",
        read_at=read_at,
        age_s=max(0.0, now - read_at) if read_at is not None else None,
        freshness="old" if read_at is not None else "none",
        source=source,
        group=group_summary,
    )
