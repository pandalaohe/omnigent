"""Attention summaries for the owner-scoped Pools overview."""

from collections.abc import Iterable

from omnigent.usage.contract import UsageAccountView, UsageAttention, UsageAttentionReason


def usage_attention(accounts: Iterable[UsageAccountView]) -> list[UsageAttention]:
    items: list[UsageAttention] = []
    for account in accounts:
        if account.state == "disabled":
            continue
        refusal = (account.mark or {}).get("provider_refusal") or {}
        rejected = (
            account.quota_source_rejection is not None
            or account.state == "stopped"
            or account.reason == "provider_quota_reached"
        )
        stale = account.freshness == "old"
        windows = [
            window
            for window in account.windows
            if account.freshness == "fresh" and not window.past_reset
        ]
        used = max(
            (w for w in windows if w.percent_used is not None),
            key=lambda w: w.percent_used or 0,
            default=None,
        )
        fast = min(
            (
                w
                for w in windows
                if w.state in {"tight", "low", "exhausted"} and w.pace_pct is not None
            ),
            key=lambda w: w.pace_pct or 0,
            default=None,
        )
        percent = used.percent_used if used is not None else None
        near_limit = percent is not None and percent > 90
        high_use = percent is not None and percent > 70
        reasons: list[UsageAttentionReason] = []
        if rejected:
            reasons.append("rejected")
        if near_limit:
            reasons.append("over_90")
        elif high_use:
            reasons.append("over_70")
        if fast is not None:
            reasons.append("fast_pace")
        if stale:
            reasons.append("stale_report")
        if not reasons:
            continue
        window = used if high_use else fast
        if account.reason == "provider_quota_reached":
            window = next(iter(windows), None)
        reset_at = refusal.get("resets_at") if rejected else None
        items.append(
            UsageAttention(
                account_id=account.id,
                severity="critical" if rejected or near_limit else "warning",
                reasons=reasons,
                window_id=window.id if window else None,
                used_pct=window.percent_used if window else None,
                reset_at=reset_at
                if reset_at is not None
                else window.resets_at
                if window
                else None,
            )
        )
    return sorted(items, key=lambda item: (item.severity != "critical", item.account_id))
