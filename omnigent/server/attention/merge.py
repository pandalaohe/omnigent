"""Merge suggestions and confirmed conversion of legacy timers/reminders into the hub."""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlHost,
    SqlPreference,
    SqlScheduledTask,
    current_workspace_id,
)
from omnigent.db.enum_codecs import encode_scheduled_task_state
from omnigent.db.utils import now_epoch, run_write_transaction
from omnigent.entities import Conversation, ScheduledTask
from omnigent.server.attention.hub import MAX_DELIVERY_TEXT_LEN, window_slot
from omnigent.server.attention.reminders import (
    MERGE_SUGGESTION_WINDOW_SECONDS,
    MIN_INTERVAL_MINUTES,
    Reminder,
    ReminderStore,
)
from omnigent.server.child_checkin import checkin_followups
from omnigent.server.scheduled.schedule import continued_sandbox_host_id, timer_interval
from omnigent.stores.host_store import delete_unused_host_in_session
from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
    SqlAlchemyScheduledTaskStore,
    _to_entity,
)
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
) -> tuple[dict[str, Any] | None, float | None, str | None]:
    """Convert a continue-mode reminder or timer into ``(when, initial_next_due_at, err)``."""
    if task.kind == "reminder" or _is_one_shot_rule(task.rrule):
        if task.next_run_at is None:
            return None, None, "missing_next_run_at"
        aligned = window_slot(float(task.next_run_at), window_minutes)
        return {"at": max(aligned, window_slot(now, window_minutes))}, None, None

    # Repeating timer: require whole minutes >= 30 and preserve the upcoming occurrence anchor.
    if task.kind == "timer":
        try:
            interval_s = timer_interval(task.rrule)
        except ValueError:
            return None, None, "unsupported_timer_rrule"
        if interval_s < MIN_INTERVAL_MINUTES * 60:
            return None, None, "interval_below_30_minutes"
        if interval_s % 60 != 0:
            return None, None, "sub_minute_interval_unsupported"
        minutes = interval_s // 60
        initial_next_due: float | None = None
        if task.next_run_at is not None:
            aligned = window_slot(float(task.next_run_at), window_minutes)
            initial_next_due = max(aligned, window_slot(now, window_minutes))
        return {"every_minutes": minutes}, initial_next_due, None

    return None, None, "not_mergeable"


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


def _validate_merge_candidate(
    task: ScheduledTask | None,
    raw_id: str,
    *,
    owner: str,
    session_lookup: Callable[[str], Conversation | None],
    check_task_owner: bool,
    window_minutes: int,
    now: float,
) -> tuple[
    tuple[ScheduledTask, Conversation, dict[str, Any], float | None, str] | None,
    dict[str, Any] | None,
]:
    if task is None:
        return None, {"id": raw_id, "reason": "not_found_or_followup"}

    if check_task_owner and task.user_id is not None and task.user_id != owner:
        return None, {"id": raw_id, "reason": "not_found"}

    if task.kind not in {"reminder", "timer"}:
        return None, {
            "id": task.id,
            "kind": task.kind,
            "reason": "automations_cannot_be_merged",
        }

    if task.session_mode != "continue" or not task.session_id:
        return None, {
            "id": task.id,
            "kind": task.kind,
            "reason": "not_continue_session_task",
        }

    if task.state != "active":
        return None, {
            "id": task.id,
            "kind": task.kind,
            "reason": f"task_state_{task.state}",
        }

    conv = session_lookup(task.session_id)
    if conv is None or conv.archived:
        return None, {
            "id": task.id,
            "kind": task.kind,
            "reason": "target_session_unavailable",
        }

    if raw_id in checkin_followups(conv.labels or {}):
        return None, {
            "id": raw_id,
            "kind": "follow_up",
            "reason": "followups_cannot_be_merged",
        }

    when, initial_next_due, reason = _convert_task_when(
        task, window_minutes=window_minutes, now=now
    )
    if when is None:
        return None, {
            "id": task.id,
            "kind": task.kind,
            "reason": reason or "cannot_convert",
        }

    text = (task.prompt or task.name or "Reminder").strip()
    if len(text) > MAX_DELIVERY_TEXT_LEN:
        text = text[: MAX_DELIVERY_TEXT_LEN - 1] + "…"
    return (task, conv, when, initial_next_due, text), None


def _purge_deleted_task_history(
    scheduled_task_store: SqlAlchemyScheduledTaskStore, task_id: str
) -> None:
    cursor = None
    try:
        while True:
            cursor = scheduled_task_store._purge_deleted_task_page(task_id, after=cursor)
            if cursor is None:
                break
    except Exception:
        _logger.exception("History cleanup deferred for merged task %s", task_id)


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
    same_engine_store = (
        scheduled_task_store
        if isinstance(scheduled_task_store, SqlAlchemyScheduledTaskStore)
        and scheduled_task_store._engine is reminders._engine
        else None
    )

    for raw_id in ids:
        task_id = raw_id.strip()
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)

        normalized_id: str | None = None
        if scheduled_task_store is not None:
            try:
                normalized_id = uuid_to_bytes(task_id).hex()
            except InvalidUuidError:
                normalized_id = None

        if normalized_id is None:
            skipped.append({"id": task_id, "reason": "not_found_or_followup"})
            continue

        if same_engine_store is not None:
            workspace_id = current_workspace_id()

            def _atomic_merge(
                session: Session,
                *,
                ws_id: int = workspace_id,
                tid: str = normalized_id,
                raw: str = task_id,
            ) -> tuple[tuple[str, str, Reminder] | None, dict[str, Any] | None]:
                # Match ScheduledTaskStore.delete() host-before-task lock order.
                host_id = continued_sandbox_host_id(tid, ws_id)
                host = session.get(SqlHost, (ws_id, host_id), with_for_update=True)
                retained = (
                    session.get(
                        SqlPreference,
                        (ws_id, "__host_lifecycle__", "retained_sandbox:" + host_id),
                        with_for_update=True,
                    )
                    if host is not None
                    else None
                )
                row = session.get(SqlScheduledTask, (ws_id, tid), with_for_update=True)
                snapshot = (
                    _to_entity(row)
                    if row is not None and row.state != encode_scheduled_task_state("deleted")
                    else None
                )
                valid, skip_entry = _validate_merge_candidate(
                    snapshot,
                    raw,
                    owner=owner,
                    session_lookup=session_lookup,
                    check_task_owner=check_task_owner,
                    window_minutes=window_minutes,
                    now=ts,
                )
                if valid is None:
                    return None, skip_entry
                assert row is not None
                task_snap, conv, when, initial_next_due, text = valid
                created = reminders.create_in_session(
                    session,
                    owner,
                    actor_id,
                    target=f"session:{conv.id}",
                    text=text,
                    when=when,
                    initial_next_due_at=initial_next_due,
                    now=ts,
                )
                row.state = encode_scheduled_task_state("deleted")
                row.next_run_at = None
                row.updated_at = now_epoch()
                if host is not None and retained is not None and retained.value == tid:
                    delete_unused_host_in_session(session, host)
                return (task_snap.id, task_snap.kind, created), None

            outcome, skip_entry = run_write_transaction(
                reminders._writes, "attention_merge_scheduled_task", _atomic_merge
            )
            if outcome is None:
                if skip_entry is not None:
                    skipped.append(skip_entry)
                continue
            merged_id, merged_kind, created = outcome
            _purge_deleted_task_history(same_engine_store, merged_id)
            merged.append(
                {
                    "scheduled_task_id": merged_id,
                    "kind": merged_kind,
                    "reminder": created.to_dict(),
                }
            )
            continue

        assert scheduled_task_store is not None
        task = scheduled_task_store.get(normalized_id)
        valid, skip_entry = _validate_merge_candidate(
            task,
            task_id,
            owner=owner,
            session_lookup=session_lookup,
            check_task_owner=check_task_owner,
            window_minutes=window_minutes,
            now=ts,
        )
        if valid is None:
            if skip_entry is not None:
                skipped.append(skip_entry)
            continue
        task_snap, conv, when, initial_next_due, text = valid
        created = reminders.create(
            owner,
            actor_id,
            target=f"session:{conv.id}",
            text=text,
            when=when,
            initial_next_due_at=initial_next_due,
            now=ts,
        )
        deleted = False
        try:
            deleted = bool(scheduled_task_store.delete(task_snap.id))
        except Exception:
            _logger.warning(
                "Failed deleting original scheduled task %s after creating reminder %s",
                task_snap.id,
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
                    "id": task_snap.id,
                    "kind": task_snap.kind,
                    "reason": "delete_original_failed",
                }
            )
            continue

        merged.append(
            {
                "scheduled_task_id": task_snap.id,
                "kind": task_snap.kind,
                "reminder": created.to_dict(),
            }
        )

    return {"merged": merged, "skipped": skipped}
