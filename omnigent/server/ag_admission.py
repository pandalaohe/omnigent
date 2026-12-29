"""Evaluate host-ordered AG destinations without mutating shared quota snapshots."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from omnigent.server.session_choice import ChoiceRequest, Link, SessionChoice, candidate_lines
from omnigent.usage.account_groups import _normalize_windows
from omnigent.usage.ag_router import MEMBER, POOLS
from omnigent.usage.contract import GroupMemberView, QuotaResolution, UsageAccountView

LAUNCH_LABEL = "omnigent.session_choice.ag_launch"


def record_launch(
    store: Any, session_id: str, runner_id: str | None, event: Mapping[str, Any]
) -> bool:
    """Display evidence only. Never use the observation as admission authority."""
    if not runner_id:
        return False
    session = store.get_conversation(session_id)
    if not session or session.runner_id != runner_id:
        return False
    member, lease = event.get("member"), event.get("lease")
    value = ""
    if (
        isinstance(member, str)
        and MEMBER.fullmatch(member)
        and isinstance(lease, str)
        and 0 < len(lease) <= 128
    ):
        value = json.dumps([session_id, runner_id, member, lease])
    if session.labels.get(LAUNCH_LABEL, "") != value:
        store.set_labels(session_id, {LAUNCH_LABEL: value})
        return True
    return False


def launch_matches(session: Any, member: object) -> bool:
    try:
        observed = json.loads(session.labels.get(LAUNCH_LABEL, "null"))
    except (TypeError, ValueError):
        return False
    return bool(
        session.runner_id
        and isinstance(observed, list)
        and len(observed) == 4
        and observed[:3] == [session.id, session.runner_id, member]
        and observed[3]
    )


def project_member(
    view: UsageAccountView, member: GroupMemberView, now: float
) -> UsageAccountView:
    group = view.group
    assert group is not None
    observed = group._member_reads[member.id]
    selected = group.model_copy(
        update={
            "pick": member.id,
            "pick_source": "router",
            "pick_disagrees": False,
            "members": [
                m.model_copy(update={"is_pick": m.id == member.id}) for m in group.members
            ],
        }
    )
    result = view.model_copy(
        update={
            "group": selected,
            "state": "exhausted"
            if any(w.remaining_pct == 0 for w in member.windows)
            else member.state or "ok",
            "reason": None,
            "windows": _normalize_windows(member.windows, member.deciding_window),
            "deciding_window": member.deciding_window,
            "pace_pct": member.pace_pct,
            "read_at": observed,
            "age_s": max(0, now - observed),
            "freshness": "fresh",
        }
    )
    # A previous member's retained windows cannot supply the new member's line.
    result._retained_windows = {}
    result._pool_observations = (True, observed)
    return result


def resolve_member(
    settings: SessionChoice,
    request: ChoiceRequest,
    link: Link,
    pool: str,
    resolution: QuotaResolution,
    floors: Mapping[str, Any],
    now: float,
    work: str | None,
) -> QuotaResolution:
    view = resolution.view
    if (
        view is None
        or view.id not in POOLS
        or view.group is None
        or view.group.declared_by != "router"
    ):
        return resolution
    group = view.group
    members = {m.id: m for m in group.members if MEMBER.fullmatch(m.id)}
    if not members or view.state in {"disabled", "stopped"}:
        return resolution
    route = request.host_routes.get("antigravity")

    def blocked(reason: str) -> QuotaResolution:
        summary = group.model_copy(
            update={
                "pick": None,
                "pick_source": None,
                "usable": 0,
                "members": [m.model_copy(update={"is_pick": False}) for m in group.members],
            }
        )
        return QuotaResolution(
            view=view.model_copy(
                update={
                    "group": summary,
                    "reason": reason,
                    "windows": [],
                    "state": "unknown",
                    "freshness": "none",
                }
            ),
            matched_claim=resolution.matched_claim,
            claim_source=resolution.claim_source,
        )

    if (
        not route
        or not route.launcher
        or not 0 <= now - route.ag_observed_at < 150
        or view.id not in route.ag_members
    ):
        return blocked("ag_route_stale")
    order = route.ag_members[view.id]
    if not order or len(order) > 16 or len(set(order)) != len(order):
        return blocked("ag_member_unavailable")
    pin = link._bound_raw_pool or link.meter
    if pin and MEMBER.fullmatch(pin):
        if pin not in order:
            return blocked("ag_member_unavailable")
        order = [pin]

    first_failure = None
    stale = False
    for key in order:
        member = members.get(key)
        if (
            member is None
            or member.status in {"disabled", "held"}
            or (key in settings.limits and settings.limits[key].max_running == 0)
            or request.pool_admission_blocks.get(key, 0) > now
        ):
            continue
        if (
            member.status == "unread"
            or key not in group._member_reads
            or not member.windows
            or any(
                w._is_fresh is False
                or w.past_reset
                or w.state == "stale"
                or w.remaining_pct is None
                or (w.resets_at is not None and w.resets_at <= now)
                for w in member.windows
            )
        ):
            stale = True
            continue
        selected = project_member(view, member, now)
        # Never transfer recovery proof from a different account.
        current = (
            resolution.model_copy(update={"view": selected})
            if key == group.pick
            else QuotaResolution(
                view=selected,
                matched_claim=resolution.matched_claim,
                claim_source=resolution.claim_source,
            )
        )
        scoped = replace(
            request,
            member_resolutions={},
            quota_resolutions={(link.agent_id, link.model): current},
        )
        lines = candidate_lines(
            settings,
            link,
            scoped,
            {pool: selected},
            floors,
            now,
            pool_override=pool,
            raw_pool_override=link._bound_raw_pool,
        )
        if any(cap.reserve is not None and line.state == "unknown" for cap, line in lines):
            stale = True
            continue
        if any(
            line.state in {"exhausted", "stop"}
            or (line.state == "warn" and work not in cap.reserve_exempt)
            for cap, line in lines
        ):
            if first_failure is None:
                first_failure = current
            continue
        return current
    if first_failure is not None:
        return first_failure
    return blocked("ag_reading_stale" if stale else "ag_member_unavailable")


def binding_for(request: ChoiceRequest, link: Link) -> dict[str, Any]:
    if request.products.get(link.agent_id) != "antigravity":
        return {}
    resolved = request.quota_for_link(link)
    view = resolved.view if resolved else None
    if (
        view
        and view.id in POOLS
        and view.group
        and view.group.pick
        and MEMBER.fullmatch(view.group.pick)
    ):
        return {"agMember": {"pool": view.id, "id": view.group.pick, "model": link.model}}
    return {}


def bound_member(
    record: Mapping[str, Any] | None, view: UsageAccountView | None, now: float
) -> UsageAccountView | None:
    """Keep the session attached to its own windows after the router moves on."""
    if not record or record.get("outcome") != "pick" or not view or not view.group:
        return None
    checks = record.get("legacyChecks")
    binding = checks.get("agMember") if isinstance(checks, dict) else None
    if not isinstance(binding, dict) or binding.get("pool") != view.id or view.id not in POOLS:
        return None
    key = binding.get("id")
    if (
        not isinstance(key, str)
        or not MEMBER.fullmatch(key)
        or key not in view.group._member_reads
    ):
        return None
    member = next((m for m in view.group.members if m.id == key), None)
    if not member or member.status in {"disabled", "unread"} or not member.windows:
        return None
    return project_member(view, member, now).model_copy(update={"display_name": member.label})
