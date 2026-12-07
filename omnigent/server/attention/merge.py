"""Merge suggestions and confirmed conversion of legacy timers/reminders into the hub."""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from omnigent.entities import Conversation, ScheduledTask
from omnigent.server.attention.hub import MAX_DELIVERY_TEXT_LEN, window_slot
from omnigent.server.attention.reminders import (
    MERGE_SUGGESTION_WINDOW_SECONDS,
    MIN_INTERVAL_MINUTES,
    ReminderStore,
)
from omnigent.server.child_checkin import checkin_followups
from omnigent.server.scheduled.schedule import timer_interval
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_logger = logging.getLogger(__name__)


def _is_one_shot_rule(rrule: str) -> bool:
    upper = rrule.upper()
    return "COUNT=1" in upper.split(";")


def _convert_task_when(
    task: ScheduledTask,
    *,
    window_minutes: int,
    now: float,
) -> tuple[dict[str, Any] | None, str | None]:
    """Convert a continue-mode ``reminder`` or ``timer`` into a hub ``when`` spec."""
    if task.kind == "reminder" or _is_one_shot_rule(task.rrule):
        if task.next_run_at is None:
            return None, "missing_next_run_at"
        aligned = window_slot(float(task.next_run_at), window_minutes)
        return {"at": max(aligned, window_slot(now, window_minutes))}, None

    # Repeating timer: check interval >= 30 minutes.
    if task.kind == "timer":
        try:
            interval_s = timer_interval(task.rrule)
        except ValueError:
            return None, "unsupported_timer_rrule"
        if interval_s < MIN_INTERVAL_MINUTES * 60:
            return None, "interval_below_30_minutes"
        minutes = max(MIN_INTERVAL_MINUTES, round(interval_s / 60))
        return {"every_minutes": minutes}, None

    return None, "not_mergeable"


def suggest_merges(
    unified_items: Sequence[Mapping[str, Any]],
    *,
    target: str | None = None,
    window_minutes: int = 30,
) -> dict[str, Any]:
    """Build merge proposals across all unified schedule items for a target (or all targets)."""
    by_target: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    non_mergeable: list[dict[str, Any]] = []
    for item in unified_items:
        item_target = item.get("target")
        if not isinstance(item_target, str):
            continue
        if target is not None and item_target != target:
            continue
        by_target[item_target].append(item)
        origin = item.get("origin")
        if origin == "scheduled_task" and not item.get("can_merge"):
            non_mergeable.append(
                {
                    **dict(item),
                    "reason": "automations_cannot_be_merged",
                }
            )
        elif origin == "child_checkin_followup":
            non_mergeable.append(
                {
                    **dict(item),
                    "reason": "followups_cannot_be_merged",
                }
            )

    suggestions: list[dict[str, Any]] = []
    other_mergeable: list[dict[str, Any]] = []
    for _tgt, rows in sorted(by_target.items()):
        mergeable = [r for r in rows if r.get("can_merge") and r.get("origin") == "scheduled_task"]
        anchors = [
            r
            for r in rows
            if isinstance(r.get("next_fire_at"), (int, float))
            and r.get("origin") in {"attention_reminder", "attention_delivery", "scheduled_task"}
        ]
        for cand in mergeable:
            fire_at = cand.get("next_fire_at")
            if not isinstance(fire_at, (int, float)):
                continue
            cand_id = str(cand["id"])
            slot = window_slot(float(fire_at), window_minutes)
            nearby_ids: list[str] = []
            for peer in anchors:
                peer_id = str(peer.get("id") or "")
                if peer_id == cand_id:
                    continue
                peer_fire = peer.get("next_fire_at")
                if not isinstance(peer_fire, (int, float)):
                    continue
                peer_slot = window_slot(float(peer_fire), window_minutes)
                if (
                    abs(float(fire_at) - float(peer_fire)) <= MERGE_SUGGESTION_WINDOW_SECONDS
                    or abs(float(fire_at) - peer_slot) <= MERGE_SUGGESTION_WINDOW_SECONDS
                    or abs(float(peer_fire) - slot) <= MERGE_SUGGESTION_WINDOW_SECONDS
                ):
                    nearby_ids.append(peer_id)
            entry = {
                **dict(cand),
                "proposed_window_at": slot,
                "nearby_ids": sorted(set(nearby_ids)),
            }
            if nearby_ids:
                suggestions.append(entry)
            else:
                other_mergeable.append(entry)

    suggestions.sort(key=lambda item: (float(item["next_fire_at"]), str(item["id"])))
    other_mergeable.sort(key=lambda item: (float(item["next_fire_at"]), str(item["id"])))
    return {
        "target": target,
        "merge_suggestions": suggestions,
        "other_mergeable": other_mergeable,
        "non_mergeable": non_mergeable,
        "excluded_sources": ["flows"],
        "notes": "Flows live in runner memory and are not listed.",
    }


def merge_scheduled_tasks(
    owner: str,
    actor_id: str,
    ids: Sequence[str],
    *,
    reminders: ReminderStore,
    scheduled_task_store: Any | None,
    session_lookup: Callable[[str], Conversation | None],
    check_task_owner: bool,
    window_minutes: int = 30,
    now: float | None = None,
) -> dict[str, Any]:
    """Convert user-confirmed ``scheduled_tasks`` reminders/timers into attention reminders."""
    ts = time.time() if now is None else float(now)
    merged: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw_id in ids:
        task_id = raw_id.strip()
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)

        task: ScheduledTask | None = None
        if scheduled_task_store is not None:
            try:
                normalized_id = uuid_to_bytes(task_id).hex()
            except InvalidUuidError:
                normalized_id = None
            if normalized_id is not None:
                task = scheduled_task_store.get(normalized_id)

        if task is None:
            skipped.append({"id": task_id, "reason": "not_found_or_followup"})
            continue

        if check_task_owner and task.user_id is not None and task.user_id != owner:
            skipped.append({"id": task_id, "reason": "not_found"})
            continue

        if task.kind not in {"reminder", "timer"}:
            skipped.append(
                {
                    "id": task.id,
                    "kind": task.kind,
                    "reason": "automations_cannot_be_merged",
                }
            )
            continue

        if task.session_mode != "continue" or not task.session_id:
            skipped.append(
                {
                    "id": task.id,
                    "kind": task.kind,
                    "reason": "not_continue_session_task",
                }
            )
            continue

        if task.state != "active":
            skipped.append(
                {
                    "id": task.id,
                    "kind": task.kind,
                    "reason": f"task_state_{task.state}",
                }
            )
            continue

        conv = session_lookup(task.session_id)
        if conv is None or conv.archived:
            skipped.append(
                {
                    "id": task.id,
                    "kind": task.kind,
                    "reason": "target_session_unavailable",
                }
            )
            continue

        # Ensure a check-in follow-up id matching a session label is never misclassified.
        if task_id in checkin_followups(conv.labels or {}):
            skipped.append(
                {
                    "id": task_id,
                    "kind": "follow_up",
                    "reason": "followups_cannot_be_merged",
                }
            )
            continue

        when, reason = _convert_task_when(task, window_minutes=window_minutes, now=ts)
        if when is None:
            skipped.append(
                {
                    "id": task.id,
                    "kind": task.kind,
                    "reason": reason or "cannot_convert",
                }
            )
            continue

        text = (task.prompt or task.name or "Reminder").strip()
        if len(text) > MAX_DELIVERY_TEXT_LEN:
            text = text[: MAX_DELIVERY_TEXT_LEN - 1] + "…"

        created = reminders.create(
            owner,
            actor_id,
            target=f"session:{conv.id}",
            text=text,
            when=when,
            now=ts,
        )
        assert scheduled_task_store is not None
        deleted = False
        try:
            deleted = bool(scheduled_task_store.delete(task.id))
        except Exception:
            _logger.warning(
                "Failed deleting original scheduled task %s after creating reminder %s",
                task.id,
                created.id,
                exc_info=True,
            )
            deleted = False
        if not deleted:
            try:
                reminders.cancel(owner, created.id, now=ts)
            except Exception:
                _logger.warning(
                    "Could not roll back merged reminder %s after delete failure",
                    created.id,
                    exc_info=True,
                )
            skipped.append(
                {
                    "id": task.id,
                    "kind": task.kind,
                    "reason": "delete_original_failed",
                }
            )
            continue

        merged.append(
            {
                "scheduled_task_id": task.id,
                "kind": task.kind,
                "reminder": created.to_dict(),
            }
        )

    return {"merged": merged, "skipped": skipped}
