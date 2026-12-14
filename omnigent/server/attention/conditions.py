"""Server-side condition evaluator for attention reminders."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.db_models import workspace_scope
from omnigent.server.attention.reminders import Reminder, ReminderStore
from omnigent.server.attention.star import (
    _is_owned_live_session,
    follow_successor,
    resolve_coordinator_session,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.routes.sessions.routes_peer import effective_owner_id
from omnigent.server.task_board.models import OPEN_PROGRESS
from omnigent.server.task_board.references import ItemRef, parse_ref
from omnigent.server.task_board.settings import (
    PersonalAttentionSettings,
    normalize_stored_attention,
)
from omnigent.stores import ConversationStore
from omnigent.stores.inbox_item_store import InboxItemStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.task_board_attention_store import AttentionStore
from omnigent.stores.task_board_store import TaskBoardStore
from omnigent.util.session_lifecycle import is_session_closed
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_logger = logging.getLogger(__name__)

_SCAN_PAGE_SIZE = 200
_MAX_OWNED_PER_TICK = 200


def _personal_window_minutes(user_preferences_store: Any | None, owner: str) -> int:
    if user_preferences_store is None:
        return PersonalAttentionSettings().window_minutes
    try:
        envelope = user_preferences_store.get(owner)
        raw = (envelope or {}).get("settings", {}).get("attention", {})
        return PersonalAttentionSettings.model_validate(
            normalize_stored_attention(raw or {})
        ).window_minutes
    except Exception:  # noqa: BLE001
        return PersonalAttentionSettings().window_minutes


def evaluate_condition(
    owner: str,
    condition: Mapping[str, Any],
    *,
    task_board_store: TaskBoardStore | None,
    attention_store: AttentionStore | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    item: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> tuple[bool, str | None]:
    """Evaluate one closed-grammar condition against persisted store state."""
    ts = time.time() if now is None else float(now)
    kind = condition.get("kind")

    if kind in {"item_closed", "item_progress"}:
        ref = condition.get("ref")
        if not isinstance(ref, str):
            return False, None
        resolved_item: Mapping[str, Any] | None = item
        if resolved_item is None:
            if task_board_store is None:
                return False, None
            parsed = parse_ref(ref)
            if not isinstance(parsed, ItemRef):
                return False, None
            items, _ = task_board_store.read_committed(
                owner, {parsed.source_id}, refs={(parsed.source_id, parsed.uid)}
            )
            if not items:
                return False, None
            resolved_item = items[0]
        gone = bool(resolved_item.get("omnigent.ai:gone"))
        progress = str(resolved_item.get("progress") or "")
        updated = str(resolved_item.get("updated") or "")
        if kind == "item_closed":
            return (progress not in OPEN_PROGRESS or gone), (updated or "closed")
        target_state = condition.get("state")
        return (not gone and progress == target_state), f"{target_state}:{updated}"

    if kind == "checklist_complete":
        ref = condition.get("ref")
        if not isinstance(ref, str) or attention_store is None:
            return False, None
        att = attention_store.get(owner, ref)
        lines = att.get("checklist") or []
        if not lines or not all(bool(line.get("done")) for line in lines):
            return False, None
        return True, f"check:{int(att.get('updated_at') or 0)}"

    if kind == "session_archived":
        session_id = condition.get("session")
        if not isinstance(session_id, str) or not session_id:
            return False, None
        try:
            conv = conversation_store.get_conversation(uuid_to_bytes(session_id).hex())
        except (InvalidUuidError, ValueError, SQLAlchemyError):
            return False, None
        if conv is None:
            return False, None
        if permission_store is not None:
            actual = effective_owner_id(conv, conversation_store, permission_store)
            if actual is not None and actual != owner:
                return False, None
            if actual is None and owner != RESERVED_USER_LOCAL:
                return False, None
        archived = (
            conv.archived
            or conv.archived_at is not None
            or is_session_closed(conv.labels, conv.title)
        )
        if not archived:
            return False, None
        return True, f"archived:{int(conv.archived_at or conv.updated_at or 0)}"

    if kind == "session_idle":
        session_id = condition.get("session")
        minutes = condition.get("minutes")
        if not isinstance(session_id, str) or not session_id or not isinstance(minutes, int):
            return False, None
        try:
            conv = conversation_store.get_conversation(uuid_to_bytes(session_id).hex())
        except (InvalidUuidError, ValueError, SQLAlchemyError):
            return False, None
        if not _is_owned_live_session(owner, conv, conversation_store, permission_store):
            return False, None
        assert conv is not None
        # Evaluate strictly against explicit persisted DB live_status == "idle".
        if conv.live_status != "idle":
            return False, None
        if conv.background_work_running or conv.pending_elicitation_count:
            return False, None
        last_activity = float(conv.updated_at or 0)
        if last_activity <= 0 or (ts - last_activity) < minutes * 60:
            return False, None
        return True, f"idle:{int(last_activity)}"

    return False, None


def _ensure_live_target(
    rem: Reminder,
    *,
    reminders: ReminderStore,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    inbox_item_store: InboxItemStore | None,
    now: float,
    project_store: ProjectStore | None = None,
) -> tuple[Reminder, str | None] | None:
    """Resolve a live target for a condition reminder, or deactivate with an Inbox notice."""
    if rem.channel == "inbox":
        return rem, "user"
    if rem.target.startswith("coordinator:"):
        project_id = rem.target.removeprefix("coordinator:")
        live_coord = resolve_coordinator_session(
            rem.owner_id,
            project_id,
            project_store=project_store,
            conversation_store=conversation_store,
            permission_store=permission_store,
        )
        if live_coord is not None:
            return rem, f"session:{live_coord}"
        try:
            reminders.deactivate_dead_target(
                rem.workspace_id,
                rem.id,
                rem.target,
                now=now,
                inbox_item_store=inbox_item_store,
                inbox_owner_id=rem.owner_id,
                inbox_title="Reminder paused: project coordinator unavailable",
                inbox_body_md=(
                    f"Condition reminder `{rem.id}` for `{rem.target}` was deactivated because "
                    f"the project has no live coordinator session.\n\n{rem.text}"
                ),
                inbox_dedupe_key=f"dead-target:reminder:{rem.id}",
            )
        except Exception:
            _logger.warning(
                "Could not deactivate dead-coordinator condition %s", rem.id, exc_info=True
            )
        return None
    if not rem.target.startswith("session:"):
        return rem, None
    session_id = rem.target.removeprefix("session:")
    conv = conversation_store.get_conversation(session_id)
    if _is_owned_live_session(rem.owner_id, conv, conversation_store, permission_store):
        return rem, None
    successor = follow_successor(
        conversation_store,
        session_id,
        owner=rem.owner_id,
        permission_store=permission_store,
    )
    if successor is not None and successor != session_id:
        new_target = f"session:{successor}"
        if reminders.move_target(rem.workspace_id, rem.id, rem.target, new_target, now=now):
            return replace(rem, target=new_target, updated_at=now), None
    try:
        reminders.deactivate_dead_target(
            rem.workspace_id,
            rem.id,
            rem.target,
            now=now,
            inbox_item_store=inbox_item_store,
            inbox_owner_id=rem.owner_id,
            inbox_title="Reminder paused: target session closed",
            inbox_body_md=(
                f"Condition reminder `{rem.id}` for `{rem.target}` was deactivated because "
                f"the session is archived with no successor.\n\n{rem.text}"
            ),
            inbox_dedupe_key=f"dead-target:reminder:{rem.id}",
        )
    except Exception:
        _logger.warning("Could not deactivate dead-target condition %s", rem.id, exc_info=True)
    return None


def evaluate_item_conditions(
    owner: str,
    refs: Iterable[str],
    *,
    reminders: ReminderStore,
    task_board_store: TaskBoardStore,
    attention_store: AttentionStore | None = None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    project_store: ProjectStore | None = None,
    inbox_item_store: InboxItemStore | None = None,
    user_preferences_store: Any | None = None,
    kinds: Collection[str] | None = None,
    items_by_ref: Mapping[str, Mapping[str, Any]] | None = None,
    now: float | None = None,
) -> int:
    """Evaluate active event-driven item/checklist conditions for the given refs."""
    unique_refs = list(dict.fromkeys(ref for ref in refs if ref))
    if not unique_refs:
        return 0
    allowed_kinds = (
        kinds if kinds is not None else ("item_closed", "item_progress", "checklist_complete")
    )
    matched_reminders = reminders.list_active_event_conditions_for_refs(
        owner, unique_refs, kinds=allowed_kinds
    )
    if not matched_reminders:
        return 0
    ts = time.time() if now is None else float(now)
    att_store = attention_store or AttentionStore("", board=task_board_store)
    window_minutes = _personal_window_minutes(user_preferences_store, owner)
    by_ref: dict[str, list[Reminder]] = {}
    for rem in matched_reminders:
        if rem.condition_ref is not None:
            by_ref.setdefault(rem.condition_ref, []).append(rem)
    fired = 0
    for ref in unique_refs:
        candidates = by_ref.get(ref)
        if not candidates:
            continue
        prefetched_item = items_by_ref.get(ref) if items_by_ref is not None else None
        for rem in candidates:
            cond = rem.when.get("condition")
            if not isinstance(cond, Mapping):
                continue
            matched, suffix = evaluate_condition(
                owner,
                cond,
                task_board_store=task_board_store,
                attention_store=att_store,
                conversation_store=conversation_store,
                permission_store=permission_store,
                item=prefetched_item,
                now=ts,
            )
            if not matched:
                continue
            resolved = _ensure_live_target(
                rem,
                reminders=reminders,
                conversation_store=conversation_store,
                permission_store=permission_store,
                inbox_item_store=inbox_item_store,
                project_store=project_store,
                now=ts,
            )
            if resolved is None:
                continue
            live_rem, deliv_target = resolved
            repeat = bool(live_rem.when.get("repeat"))
            dedupe_key = (
                f"condition:{live_rem.id}:{suffix or int(ts)}"
                if repeat
                else f"condition:{live_rem.id}:once"
            )
            if (
                reminders.fire_event_condition(
                    live_rem,
                    dedupe_key=dedupe_key[:255],
                    now=ts,
                    window_minutes=window_minutes,
                    delivery_target=deliv_target,
                )
                is not None
            ):
                fired += 1
    return fired


def evaluate_session_archived_conditions(
    archived_session_ids: Iterable[str],
    *,
    reminders: ReminderStore,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    project_store: ProjectStore | None = None,
    inbox_item_store: InboxItemStore | None = None,
    user_preferences_store: Any | None = None,
    now: float | None = None,
) -> int:
    """Evaluate active event-driven ``session_archived`` conditions on archive."""
    ts = time.time() if now is None else float(now)
    fired = 0
    for sid in archived_session_ids:
        conv = conversation_store.get_conversation(sid)
        if conv is None:
            continue
        owner = (
            effective_owner_id(conv, conversation_store, permission_store) or RESERVED_USER_LOCAL
        )
        cond_ref = f"session:{sid}"
        candidates = reminders.list_active_event_conditions(
            owner, cond_ref, kinds=("session_archived",)
        )
        if not candidates:
            continue
        window_minutes = _personal_window_minutes(user_preferences_store, owner)
        for rem in candidates:
            cond = rem.when.get("condition")
            if not isinstance(cond, Mapping):
                continue
            matched, suffix = evaluate_condition(
                owner,
                cond,
                task_board_store=None,
                attention_store=None,
                conversation_store=conversation_store,
                permission_store=permission_store,
                now=ts,
            )
            if not matched:
                continue
            resolved = _ensure_live_target(
                rem,
                reminders=reminders,
                conversation_store=conversation_store,
                permission_store=permission_store,
                inbox_item_store=inbox_item_store,
                project_store=project_store,
                now=ts,
            )
            if resolved is None:
                continue
            live_rem, deliv_target = resolved
            repeat = bool(live_rem.when.get("repeat"))
            dedupe_key = (
                f"condition:{live_rem.id}:{suffix or int(ts)}"
                if repeat
                else f"condition:{live_rem.id}:once"
            )
            if (
                reminders.fire_event_condition(
                    live_rem,
                    dedupe_key=dedupe_key[:255],
                    now=ts,
                    window_minutes=window_minutes,
                    delivery_target=deliv_target,
                )
                is not None
            ):
                fired += 1
    return fired


async def evaluate_tick_conditions(
    *,
    reminders: ReminderStore,
    task_board_store: TaskBoardStore | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    inbox_item_store: InboxItemStore | None,
    user_preferences_store: Any | None,
    owned_hosts: Callable[[Sequence[str]], Awaitable[Collection[str]]],
    target_host_key: Callable[..., str],
    now: float,
    all_workspaces: bool = True,
    session_idle_cursor: str | None = None,
    project_store: ProjectStore | None = None,
) -> tuple[int, str | None]:
    """Evaluate interval-polled conditions and non-interval ``session_idle`` conditions on tick."""
    att_store = (
        AttentionStore("", board=task_board_store) if task_board_store is not None else None
    )
    fired = 0

    # 1. Interval-polled condition reminders ({condition, every_minutes}).
    owned_processed = 0
    after: tuple[float, str] | None = None
    while owned_processed < _MAX_OWNED_PER_TICK:
        due = await asyncio.to_thread(
            reminders.list_due_interval_conditions,
            now,
            all_workspaces=all_workspaces,
            limit=_SCAN_PAGE_SIZE,
            after=after,
        )
        if not due:
            break
        last = due[-1]
        assert last.next_due_at is not None
        after = (last.next_due_at, last.id)
        key_by_id = await asyncio.to_thread(
            lambda batch: {
                rem.id: target_host_key(
                    rem.workspace_id,
                    rem.target,
                    owner_id=rem.owner_id,
                    channel=rem.channel,
                )
                for rem in batch
            },
            due,
        )
        owned = set(await owned_hosts(sorted(set(key_by_id.values()))))
        for rem in due:
            if key_by_id[rem.id] not in owned:
                continue

            def _eval_interval(target_rem: Reminder = rem) -> bool:
                with workspace_scope(target_rem.workspace_id):
                    resolved = _ensure_live_target(
                        target_rem,
                        reminders=reminders,
                        conversation_store=conversation_store,
                        permission_store=permission_store,
                        inbox_item_store=inbox_item_store,
                        project_store=project_store,
                        now=now,
                    )
                    if resolved is None:
                        return False
                    live_rem, deliv_target = resolved
                    cond = live_rem.when.get("condition")
                    matched = False
                    if isinstance(cond, Mapping):
                        matched, _ = evaluate_condition(
                            live_rem.owner_id,
                            cond,
                            task_board_store=task_board_store,
                            attention_store=att_store,
                            conversation_store=conversation_store,
                            permission_store=permission_store,
                            now=now,
                        )
                    window_minutes = _personal_window_minutes(
                        user_preferences_store, live_rem.owner_id
                    )
                    created = reminders.advance_interval_condition(
                        live_rem,
                        matched=matched,
                        now=now,
                        window_minutes=window_minutes,
                        delivery_target=deliv_target,
                    )
                    return created is not None

            try:
                if await asyncio.to_thread(_eval_interval):
                    fired += 1
            except Exception:
                _logger.warning("Interval condition %s evaluation failed", rem.id, exc_info=True)
            owned_processed += 1
            if owned_processed >= _MAX_OWNED_PER_TICK:
                break
        if len(due) < _SCAN_PAGE_SIZE:
            break

    # 2. Non-interval session_idle conditions ({condition: {kind: session_idle, ...}}).
    # Rotate the keyset cursor across ticks so busy/repeat rows cannot starve later IDs.
    owned_idle = 0
    after_id: str | None = session_idle_cursor
    next_idle_cursor: str | None = None
    while owned_idle < _MAX_OWNED_PER_TICK:
        idle_rems = await asyncio.to_thread(
            reminders.list_active_session_idle_conditions,
            all_workspaces=all_workspaces,
            limit=_SCAN_PAGE_SIZE,
            after_id=after_id,
        )
        if not idle_rems:
            next_idle_cursor = None
            break
        after_id = idle_rems[-1].id
        key_by_id = await asyncio.to_thread(
            lambda batch: {
                rem.id: target_host_key(
                    rem.workspace_id,
                    rem.target,
                    owner_id=rem.owner_id,
                    channel=rem.channel,
                )
                for rem in batch
            },
            idle_rems,
        )
        owned = set(await owned_hosts(sorted(set(key_by_id.values()))))
        budget_exhausted = False
        for rem in idle_rems:
            if key_by_id[rem.id] not in owned:
                continue

            def _eval_idle(target_rem: Reminder = rem) -> bool:
                with workspace_scope(target_rem.workspace_id):
                    resolved = _ensure_live_target(
                        target_rem,
                        reminders=reminders,
                        conversation_store=conversation_store,
                        permission_store=permission_store,
                        inbox_item_store=inbox_item_store,
                        project_store=project_store,
                        now=now,
                    )
                    if resolved is None:
                        return False
                    live_rem, deliv_target = resolved
                    cond = live_rem.when.get("condition")
                    if not isinstance(cond, Mapping):
                        return False
                    matched, suffix = evaluate_condition(
                        live_rem.owner_id,
                        cond,
                        task_board_store=task_board_store,
                        attention_store=att_store,
                        conversation_store=conversation_store,
                        permission_store=permission_store,
                        now=now,
                    )
                    if not matched:
                        return False
                    window_minutes = _personal_window_minutes(
                        user_preferences_store, live_rem.owner_id
                    )
                    repeat = bool(live_rem.when.get("repeat"))
                    dedupe_key = (
                        f"condition:{live_rem.id}:{suffix or int(now)}"
                        if repeat
                        else f"condition:{live_rem.id}:once"
                    )
                    return (
                        reminders.fire_event_condition(
                            live_rem,
                            dedupe_key=dedupe_key[:255],
                            now=now,
                            window_minutes=window_minutes,
                            delivery_target=deliv_target,
                        )
                        is not None
                    )

            try:
                if await asyncio.to_thread(_eval_idle):
                    fired += 1
            except Exception:
                _logger.warning(
                    "session_idle condition %s evaluation failed", rem.id, exc_info=True
                )
            owned_idle += 1
            if owned_idle >= _MAX_OWNED_PER_TICK:
                next_idle_cursor = rem.id
                budget_exhausted = True
                break
        if budget_exhausted:
            break
        if len(idle_rems) < _SCAN_PAGE_SIZE:
            next_idle_cursor = None
            break

    return fired, next_idle_cursor
