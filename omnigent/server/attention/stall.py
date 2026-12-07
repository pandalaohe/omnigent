"""Stall nudge and done-unticked evaluators for the attention schedule hub."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import select

from omnigent.db.db_models import (
    SqlTaskBoardAttention,
    SqlTaskBoardItem,
    current_workspace_id,
    workspace_scope,
)
from omnigent.server.attention.hub import (
    MAX_DELIVERY_TEXT_LEN,
    AttentionHub,
    bounded_dedupe_key,
)
from omnigent.server.attention.star import follow_successor
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.task_board.models import OPEN_PROGRESS, utc_timestamp
from omnigent.server.task_board.references import ItemRef, parse_ref
from omnigent.server.task_board.settings import (
    PersonalAttentionSettings,
    ProjectAttentionSettings,
    normalize_stored_attention,
)
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.task_board_attention_store import AttentionStore
from omnigent.stores.task_board_store import TaskBoardStore

_logger = logging.getLogger(__name__)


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


def _project_attention_settings(
    project_store: ProjectStore | None,
    owner: str,
    project_id: str | None,
) -> ProjectAttentionSettings:
    if not project_id or project_store is None:
        return ProjectAttentionSettings()
    project = project_store.get(project_id, user_id=owner)
    if project is None and owner == RESERVED_USER_LOCAL:
        project = project_store.get(project_id, user_id=None)
    if project is None:
        return ProjectAttentionSettings()
    raw = (project.config or {}).get("orchestration", {}).get("attention") or {}
    return ProjectAttentionSettings.model_validate(raw)


def _span_session_id(entry: Mapping[str, Any]) -> str | None:
    raw = entry.get("session") or entry.get("session_id")
    if not isinstance(raw, str) or not raw:
        return None
    return raw.removeprefix("session:")


def _resolve_owner_or_worker_session(
    owner: str,
    item: Mapping[str, Any],
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
) -> str | None:
    """Resolve item owner session, falling back to newest live workedBy session."""
    item_owner = item.get("omnigent.ai:owner")
    if isinstance(item_owner, str) and item_owner.startswith("session:"):
        sid = item_owner.removeprefix("session:")
        live = follow_successor(
            conversation_store, sid, owner=owner, permission_store=permission_store
        )
        if live is not None:
            return live
    worked_by = item.get("omnigent.ai:workedBy")
    spans = (
        [entry for entry in worked_by if isinstance(entry, Mapping)]
        if isinstance(worked_by, list)
        else []
    )
    for span in reversed(spans):
        sid = _span_session_id(span)
        if not sid:
            continue
        live = follow_successor(
            conversation_store, sid, owner=owner, permission_store=permission_store
        )
        if live is not None:
            return live
    return None


def _item_project_id(
    owner: str,
    item: Mapping[str, Any],
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
) -> str | None:
    group = item.get("omnigent.ai:group")
    if isinstance(group, Mapping) and isinstance(group.get("id"), str) and group["id"]:
        return group["id"]
    worked_by = item.get("omnigent.ai:workedBy")
    spans = (
        [entry for entry in worked_by if isinstance(entry, Mapping)]
        if isinstance(worked_by, list)
        else []
    )
    for span in reversed(spans):
        sid = _span_session_id(span)
        if not sid:
            continue
        live = follow_successor(
            conversation_store, sid, owner=owner, permission_store=permission_store
        )
        conv = conversation_store.get_conversation(live) if live is not None else None
        if conv is not None and conv.project_id:
            return conv.project_id
    return None


def evaluate_done_unticked_for_items(
    owner: str,
    items: Iterable[Mapping[str, Any]],
    *,
    hub: AttentionHub,
    task_board_store: TaskBoardStore,
    attention_store: AttentionStore | None = None,
    project_store: ProjectStore | None = None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    window_minutes: int = 30,
    now: float | None = None,
) -> int:
    """Enqueue at most one windowed ``done_unticked`` wake per completed unticked item."""
    ts = time.time() if now is None else float(now)
    att_store = attention_store or AttentionStore("", board=task_board_store)
    enqueued = 0
    for item in items:
        if item.get("progress") != "completed" or item.get("omnigent.ai:gone"):
            continue
        source = item.get("omnigent.ai:source")
        uid = item.get("uid")
        if not isinstance(source, str) or not isinstance(uid, str):
            continue
        ref = f"{source}/{uid}"
        try:
            dedupe_key = bounded_dedupe_key("done_unticked", ref)
            durable = hub.list_durable_events(owner, ref, kind="done_unticked")
            if "done_unticked:once" in durable:
                continue
            existing_deliv = hub.get_by_dedupe_key(owner, dedupe_key)
            if existing_deliv is not None:
                hub.ensure_durable_event(
                    owner,
                    ref,
                    event_id="done_unticked:once",
                    event_kind="done_unticked",
                    event_time=existing_deliv.created_at,
                    event_payload={"delivery_id": existing_deliv.id},
                )
                continue
            att = att_store.get(owner, ref)
            if att.get("star") == -1:
                continue
            unticked = [line for line in (att.get("checklist") or []) if not line.get("done")]
            if not unticked:
                continue
            events = att_store.events(owner, ref)
            if any(ev.get("kind") == "close_reason" for ev in events):
                continue
            project_id = _item_project_id(
                owner,
                item,
                conversation_store=conversation_store,
                permission_store=permission_store,
            )
            settings = _project_attention_settings(project_store, owner, project_id)
            if not settings.done_unticked_nudge:
                continue
            target_sid = _resolve_owner_or_worker_session(
                owner,
                item,
                conversation_store=conversation_store,
                permission_store=permission_store,
            )
            if target_sid is None:
                continue
            title = str(item.get("title") or ref).strip()
            text = (
                f"Task {ref} ({title}) is completed with {len(unticked)} unticked checklist "
                f"item(s) and no close reason. Verify remaining items or record a reason."
            )
            if len(text) > MAX_DELIVERY_TEXT_LEN:
                text = text[: MAX_DELIVERY_TEXT_LEN - 1] + "…"
            _, inserted = hub.enqueue_with_durable_event(
                owner,
                f"session:{target_sid}",
                "done_unticked",
                text,
                ref=ref,
                event_id="done_unticked:once",
                event_kind="done_unticked",
                urgency="normal",
                mode="wake",
                dedupe_key=dedupe_key,
                created_actor="system",
                window_minutes=window_minutes,
                now=ts,
            )
            if inserted:
                enqueued += 1
        except Exception:
            _logger.warning("Could not evaluate done_unticked for %s", ref, exc_info=True)
    return enqueued


def evaluate_stalls_for_owner(
    owner: str,
    *,
    hub: AttentionHub,
    task_board_store: TaskBoardStore,
    attention_store: AttentionStore | None = None,
    project_store: ProjectStore | None = None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    user_preferences_store: Any | None = None,
    allowed_session_ids: Collection[str] | None = None,
    now: float | None = None,
) -> int:
    """Evaluate open owned items for stalls and enqueue bounded windowed nudges."""
    ts = time.time() if now is None else float(now)
    att_store = attention_store or AttentionStore("", board=task_board_store)
    window_minutes = _personal_window_minutes(user_preferences_store, owner)
    items, _ = task_board_store.read_committed(owner, progress=set(OPEN_PROGRESS))
    if not items:
        return 0
    enqueued = 0
    for item in items:
        if item.get("omnigent.ai:gone") or item.get("progress") not in OPEN_PROGRESS:
            continue
        item_owner = item.get("omnigent.ai:owner")
        if not isinstance(item_owner, str) or not item_owner.startswith("session:"):
            continue
        if item.get("omnigent.ai:waiting"):
            continue
        raw_sid = item_owner.removeprefix("session:")
        live_sid = follow_successor(
            conversation_store, raw_sid, owner=owner, permission_store=permission_store
        )
        if live_sid is None:
            continue
        if allowed_session_ids is not None and live_sid not in allowed_session_ids:
            continue
        conv = conversation_store.get_conversation(live_sid)
        if conv is None:
            continue
        if (
            conv.live_status in {"running", "waiting"}
            or conv.background_work_running
            or conv.pending_elicitation_count
        ):
            continue
        ref = f"{item['omnigent.ai:source']}/{item['uid']}"
        try:
            att = att_store.get(owner, ref)
            if att.get("star") == -1:
                continue
            snooze_until = att.get("snooze_until")
            if isinstance(snooze_until, (int, float)) and snooze_until > ts:
                continue
            project_id = _item_project_id(
                owner,
                item,
                conversation_store=conversation_store,
                permission_store=permission_store,
            )
            settings = _project_attention_settings(project_store, owner, project_id)
            if settings.stall_after_minutes <= 0 or settings.max_nudges <= 0:
                continue
            interval = settings.stall_after_minutes * 60.0
            item_updated = utc_timestamp(item["updated"]) if item.get("updated") else 0.0
            last_activity = max(item_updated, float(conv.updated_at or 0))
            elapsed = ts - last_activity
            expected = AttentionStore.effective_expected_by(att, dict(item), settings.model_dump())
            overdue = expected is not None and ts >= expected
            if elapsed < interval and not overdue:
                continue

            # Find next unissued nudge in 1..max_nudges using durable ledger + deliveries.
            durable = hub.list_durable_events(owner, ref, kind="stall_nudge")
            next_nudge: int | None = None
            prev_created_at: float | None = None
            for n in range(1, settings.max_nudges + 1):
                marker = durable.get(f"stall:{n}")
                if marker is not None:
                    prev_created_at = marker[0]
                    continue
                existing = hub.get_by_dedupe_key(owner, bounded_dedupe_key("stall", ref, str(n)))
                if existing is None:
                    next_nudge = n
                    break
                hub.ensure_durable_event(
                    owner,
                    ref,
                    event_id=f"stall:{n}",
                    event_kind="stall_nudge",
                    event_time=existing.created_at,
                    event_payload={"nudge": n, "delivery_id": existing.id},
                )
                prev_created_at = existing.created_at
            if next_nudge is None:
                continue
            if next_nudge >= 2:
                # Subsequent nudges require >= n * interval idle (or interval after overdue/prev).
                by_elapsed = elapsed >= next_nudge * interval
                by_overdue = (
                    overdue
                    and expected is not None
                    and ts >= expected + (next_nudge - 1) * interval
                    and (prev_created_at is None or ts - prev_created_at >= interval)
                )
                if not (by_elapsed or by_overdue):
                    continue

            title = str(item.get("title") or ref).strip()
            idle_minutes = max(0, int(elapsed // 60))
            reason_part = (
                "past expected-by" if overdue and elapsed < interval else f"idle {idle_minutes}m"
            )
            text = (
                f"Stall nudge {next_nudge}/{settings.max_nudges} for {ref} ({title}): "
                f"{reason_part}. Update progress or note what is blocking."
            )
            if len(text) > MAX_DELIVERY_TEXT_LEN:
                text = text[: MAX_DELIVERY_TEXT_LEN - 1] + "…"
            _, inserted = hub.enqueue_with_durable_event(
                owner,
                f"session:{live_sid}",
                "stall",
                text,
                ref=ref,
                event_id=f"stall:{next_nudge}",
                event_kind="stall_nudge",
                event_payload={"nudge": next_nudge},
                urgency="normal",
                mode="wake",
                dedupe_key=bounded_dedupe_key("stall", ref, str(next_nudge)),
                created_actor="system",
                window_minutes=window_minutes,
                now=ts,
            )
            if inserted:
                enqueued += 1
        except Exception:
            _logger.warning("Could not evaluate stall nudge for %s", ref, exc_info=True)
    return enqueued


def _discover_board_owners(
    task_board_store: TaskBoardStore,
    *,
    all_workspaces: bool = True,
) -> list[tuple[int, str]]:
    def read(session: Any) -> list[tuple[int, str]]:
        stmt = select(SqlTaskBoardItem.workspace_id, SqlTaskBoardItem.owner_id).distinct()
        if not all_workspaces:
            stmt = stmt.where(SqlTaskBoardItem.workspace_id == current_workspace_id())
        return [(int(ws), str(owner)) for ws, owner in session.execute(stmt).all()]

    return task_board_store._read("attention_stall_owners", read)


def _completed_unticked_refs(
    task_board_store: TaskBoardStore,
    owner: str,
) -> list[tuple[str, str]]:
    def read(session: Any) -> list[tuple[str, str]]:
        rows = session.scalars(
            select(SqlTaskBoardAttention).where(
                *task_board_store._scope(SqlTaskBoardAttention, owner)
            )
        )
        refs: list[tuple[str, str]] = []
        for row in rows:
            if row.star == -1 or not row.checklist:
                continue
            if not any(not line.get("done") for line in row.checklist):
                continue
            parsed = parse_ref(row.ref)
            if isinstance(parsed, ItemRef):
                refs.append((parsed.source_id, parsed.uid))
        return refs

    return task_board_store._read("attention_done_unticked_refs", read)


async def evaluate_stalls_and_done_unticked_tick(
    *,
    hub: AttentionHub,
    task_board_store: TaskBoardStore | None,
    project_store: ProjectStore | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    user_preferences_store: Any | None,
    owned_hosts: Callable[[Sequence[str]], Awaitable[Collection[str]]],
    target_host_key: Callable[[int, str], str],
    now: float,
    all_workspaces: bool = True,
) -> dict[str, int]:
    """Run stall and done-unticked evaluators across board owners on the dispatcher tick."""
    if task_board_store is None:
        return {"stalls_enqueued": 0, "done_unticked_enqueued": 0}
    owners = await asyncio.to_thread(
        _discover_board_owners, task_board_store, all_workspaces=all_workspaces
    )
    att_store = AttentionStore("", board=task_board_store)
    stalls_total = 0
    done_unticked_total = 0

    for ws_id, owner in owners:
        # Collect candidate session targets for host-affinity filtering.
        def _candidate_sessions(
            ws: int = ws_id, own: str = owner
        ) -> tuple[dict[str, str], list[dict[str, Any]]]:
            with workspace_scope(ws):
                open_items, _ = task_board_store.read_committed(own, progress=set(OPEN_PROGRESS))
                keys: dict[str, str] = {}
                for item in open_items:
                    raw_owner = item.get("omnigent.ai:owner")
                    if isinstance(raw_owner, str) and raw_owner.startswith("session:"):
                        try:
                            live = follow_successor(
                                conversation_store,
                                raw_owner.removeprefix("session:"),
                                owner=own,
                                permission_store=permission_store,
                            )
                            if live is not None:
                                keys[live] = target_host_key(ws, f"session:{live}")
                        except Exception:
                            _logger.warning(
                                "Skipping malformed stall candidate owner %r",
                                raw_owner,
                                exc_info=True,
                            )
                unticked_refs = _completed_unticked_refs(task_board_store, own)
                completed_items: list[dict[str, Any]] = []
                if unticked_refs:
                    loaded, _ = task_board_store.read_committed(
                        own, refs=set(unticked_refs), progress={"completed"}
                    )
                    for item in loaded:
                        try:
                            live = _resolve_owner_or_worker_session(
                                own,
                                item,
                                conversation_store=conversation_store,
                                permission_store=permission_store,
                            )
                            if live is not None:
                                keys[live] = target_host_key(ws, f"session:{live}")
                                completed_items.append(item)
                        except Exception:
                            _logger.warning(
                                "Skipping malformed done_unticked candidate %r",
                                item.get("uid"),
                                exc_info=True,
                            )
                return keys, completed_items

        session_keys, completed_candidates = await asyncio.to_thread(_candidate_sessions)
        if not session_keys:
            continue
        owned = set(await owned_hosts(sorted(set(session_keys.values()))))
        allowed_sids = {sid for sid, key in session_keys.items() if key in owned}
        if not allowed_sids:
            continue

        def _run_owner(
            ws: int = ws_id,
            own: str = owner,
            allowed: set[str] = allowed_sids,
            completed: list[dict[str, Any]] = completed_candidates,
        ) -> tuple[int, int]:
            with workspace_scope(ws):
                stalled = evaluate_stalls_for_owner(
                    own,
                    hub=hub,
                    task_board_store=task_board_store,
                    attention_store=att_store,
                    project_store=project_store,
                    conversation_store=conversation_store,
                    permission_store=permission_store,
                    user_preferences_store=user_preferences_store,
                    allowed_session_ids=allowed,
                    now=now,
                )
                owned_completed = [
                    item
                    for item in completed
                    if _resolve_owner_or_worker_session(
                        own,
                        item,
                        conversation_store=conversation_store,
                        permission_store=permission_store,
                    )
                    in allowed
                ]
                window_minutes = _personal_window_minutes(user_preferences_store, own)
                done_u = evaluate_done_unticked_for_items(
                    own,
                    owned_completed,
                    hub=hub,
                    task_board_store=task_board_store,
                    attention_store=att_store,
                    project_store=project_store,
                    conversation_store=conversation_store,
                    permission_store=permission_store,
                    window_minutes=window_minutes,
                    now=now,
                )
                return stalled, done_u

        stalled_n, done_n = await asyncio.to_thread(_run_owner)
        stalls_total += stalled_n
        done_unticked_total += done_n

    return {
        "stalls_enqueued": stalls_total,
        "done_unticked_enqueued": done_unticked_total,
    }
