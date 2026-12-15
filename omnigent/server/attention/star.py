"""Star routing, star-change wake notices, root star-list ride-alongs, and coordinator clear."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from omnigent.entities import Conversation
from omnigent.server.attention.hub import (
    MAX_DELIVERY_TEXT_LEN,
    AttentionHub,
    Delivery,
    bounded_dedupe_key,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.routes.sessions.routes_peer import (
    effective_owner_id,
    resolve_succeeded_by,
)
from omnigent.server.task_board.models import OPEN_PROGRESS
from omnigent.server.task_board.references import ItemRef, parse_ref
from omnigent.server.task_board.settings import ProjectAttentionSettings
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SUCCEEDED_BY_LABEL_KEY
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.task_board_attention_store import AttentionStore
from omnigent.stores.task_board_store import TaskBoardStore
from omnigent.util.session_lifecycle import is_session_closed
from omnigent.util.uuid import InvalidUuidError, parse_uuid, uuid_to_bytes

_logger = logging.getLogger(__name__)

MAX_STAR_LIST_ITEMS = 10


def _is_live_session(conv: Conversation | None) -> bool:
    return (
        conv is not None
        and not conv.archived
        and conv.archived_at is None
        and not is_session_closed(conv.labels, conv.title)
    )


def _is_owned_live_session(
    owner: str,
    conv: Conversation | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> bool:
    if not _is_live_session(conv):
        return False
    assert conv is not None
    if permission_store is None:
        return True
    actual = effective_owner_id(conv, conversation_store, permission_store)
    if actual is None:
        return owner == RESERVED_USER_LOCAL
    return actual == owner


def follow_successor(
    conversation_store: ConversationStore,
    session_id: str,
    *,
    owner: str | None = None,
    permission_store: PermissionStore | None = None,
) -> str | None:
    """Follow ``omnigent.succeeded_by`` links and return the final owned live session id."""
    try:
        normalized = uuid_to_bytes(session_id).hex()
        resolved = resolve_succeeded_by(conversation_store, normalized)
        conv = conversation_store.get_conversation(uuid_to_bytes(resolved).hex())
    except (InvalidUuidError, ValueError, SQLAlchemyError):
        return None
    if conv is None or not _is_live_session(conv):
        return None
    if owner is not None and not _is_owned_live_session(
        owner, conv, conversation_store, permission_store
    ):
        return None
    return conv.id


def _span_session_id(entry: dict[str, Any]) -> str | None:
    raw = entry.get("session") or entry.get("session_id")
    if not isinstance(raw, str) or not raw:
        return None
    return raw.removeprefix("session:")


def _item_project_id(
    owner: str,
    parsed: ItemRef,
    item: dict[str, Any],
    spans: Sequence[dict[str, Any]],
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
) -> str | None:
    raw_project = item.get("omnigent.ai:project")
    group = item.get("omnigent.ai:group")
    group_id = group.get("id") if isinstance(group, dict) else None
    if parsed.source_id == "native":
        for candidate in (raw_project, group_id):
            if isinstance(candidate, str) and (project_id := parse_uuid(candidate)) is not None:
                return project_id
        return None
    if isinstance(raw_project, str) and (project_id := parse_uuid(raw_project)) is not None:
        return project_id
    for span in reversed(spans):
        sid = _span_session_id(span)
        if not sid:
            continue
        live_sid = follow_successor(
            conversation_store, sid, owner=owner, permission_store=permission_store
        )
        conv = conversation_store.get_conversation(live_sid) if live_sid is not None else None
        if conv is not None and conv.project_id:
            return conv.project_id
    if isinstance(group_id, str):
        return parse_uuid(group_id)
    return None


def resolve_coordinator_session(
    owner: str,
    project_id: str,
    *,
    project_store: ProjectStore | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
) -> str | None:
    """Resolve a project's live coordinator session id, following ``succeeded_by``."""
    normalized = parse_uuid(project_id) if project_id else None
    if normalized is None or project_store is None:
        return None
    project = project_store.get(normalized, user_id=owner)
    if project is None and owner == RESERVED_USER_LOCAL:
        project = project_store.get(normalized, user_id=None)
    if project is None:
        return None
    raw_orch = (project.config or {}).get("orchestration")
    if not isinstance(raw_orch, dict):
        return None
    raw_att = raw_orch.get("attention")
    if not isinstance(raw_att, dict):
        return None
    try:
        settings = ProjectAttentionSettings.model_validate(raw_att)
    except Exception:  # noqa: BLE001
        return None
    if not settings.coordinator_session_id:
        return None
    return follow_successor(
        conversation_store,
        settings.coordinator_session_id,
        owner=owner,
        permission_store=permission_store,
    )


def resolve_star_target(
    owner: str,
    ref: str,
    *,
    task_board_store: TaskBoardStore | None,
    project_store: ProjectStore | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
) -> str | None:
    """Resolve an item ref to an owned live session: coordinator -> newest workedBy -> None."""
    parsed = parse_ref(ref)
    if not isinstance(parsed, ItemRef) or task_board_store is None:
        return None
    items, _ = task_board_store.read_committed(
        owner, {parsed.source_id}, refs={(parsed.source_id, parsed.uid)}
    )
    if not items:
        return None
    item = items[0]
    worked_by = item.get("omnigent.ai:workedBy")
    spans = (
        [entry for entry in worked_by if isinstance(entry, dict)]
        if isinstance(worked_by, list)
        else []
    )
    project_id = _item_project_id(
        owner,
        parsed,
        item,
        spans,
        conversation_store=conversation_store,
        permission_store=permission_store,
    )
    normalized_project = parse_uuid(project_id) if project_id else None
    if normalized_project and project_store is not None:
        project = project_store.get(normalized_project, user_id=owner)
        if project is None and owner == RESERVED_USER_LOCAL:
            project = project_store.get(normalized_project, user_id=None)
        if project is not None:
            raw_att = (project.config or {}).get("orchestration", {}).get("attention") or {}
            settings = ProjectAttentionSettings.model_validate(raw_att)
            if settings.coordinator_session_id:
                live_coord = follow_successor(
                    conversation_store,
                    settings.coordinator_session_id,
                    owner=owner,
                    permission_store=permission_store,
                )
                if live_coord is not None:
                    return live_coord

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


def notify_star_change(
    owner: str,
    actor: str,
    ref: str,
    star: int,
    event_id: str,
    *,
    reason: str | None = None,
    hub: AttentionHub,
    task_board_store: TaskBoardStore,
    project_store: ProjectStore | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    window_minutes: int = 30,
    now: float | None = None,
) -> Delivery | None:
    """Enqueue one windowed wake delivery when an item's star value changes."""
    target_sid = resolve_star_target(
        owner,
        ref,
        task_board_store=task_board_store,
        project_store=project_store,
        conversation_store=conversation_store,
        permission_store=permission_store,
    )
    if target_sid is None:
        return None
    title = ref
    parsed = parse_ref(ref)
    if isinstance(parsed, ItemRef):
        items, _ = task_board_store.read_committed(
            owner, {parsed.source_id}, refs={(parsed.source_id, parsed.uid)}
        )
        if items and isinstance(items[0].get("title"), str) and items[0]["title"].strip():
            title = items[0]["title"].strip()
    star_label = "+1" if star > 0 else ("-1" if star < 0 else "0")
    actor_label = actor.removeprefix("user:") if actor.startswith("user:") else actor
    text = f"★{star_label} {ref}: {title} (by {actor_label})"
    if reason and reason.strip():
        text = f"{text} — {reason.strip()}"
    if len(text) > MAX_DELIVERY_TEXT_LEN:
        text = text[: MAX_DELIVERY_TEXT_LEN - 1] + "…"
    return hub.enqueue(
        owner,
        f"session:{target_sid}",
        "star",
        text,
        ref=ref,
        urgency="normal",
        mode="wake",
        dedupe_key=bounded_dedupe_key("star", ref, event_id),
        created_actor=actor,
        window_minutes=window_minutes,
        now=now,
    )


def format_star_list(
    starred_plus: Sequence[tuple[str, str]],
    starred_minus: Sequence[tuple[str, str]] = (),
) -> str | None:
    """Format the project star-list ride-along payload within the delivery length limit."""
    if not starred_plus and not starred_minus:
        return None
    lines: list[str] = []
    if starred_plus:
        lines.append("Starred (+1) items for this project:")
        for ref, title in starred_plus[:MAX_STAR_LIST_ITEMS]:
            clean_title = " ".join(title.split())
            if len(clean_title) > 72:
                clean_title = clean_title[:71] + "…"
            lines.append(f"- {ref}: {clean_title}")
    if starred_minus:
        minus_refs = ", ".join(ref for ref, _ in starred_minus[:MAX_STAR_LIST_ITEMS])
        lines.append(f"Deprioritized (-1) — do not dispatch unless asked: {minus_refs}")
    else:
        lines.append("Do not dispatch -1 starred items unless asked.")
    text = "\n".join(lines)
    if len(text) > MAX_DELIVERY_TEXT_LEN:
        text = text[: MAX_DELIVERY_TEXT_LEN - 1] + "…"
    return text


def enqueue_star_list(
    conv: Conversation | None,
    *,
    hub: AttentionHub,
    task_board_store: TaskBoardStore,
    attention_store: AttentionStore | None = None,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
    owner_id: str | None = None,
    now: float | None = None,
) -> Delivery | None:
    """Enqueue or replace the pending ``star_list`` ride-along for a live root session."""
    if not _is_live_session(conv):
        return None
    assert conv is not None
    if conv.parent_conversation_id is not None:
        return None
    if (conv.labels or {}).get(SIDE_CHAT_LABEL_KEY):
        return None
    if not conv.project_id:
        return None
    owner = owner_id
    if owner is None and conversation_store is not None:
        owner = effective_owner_id(conv, conversation_store, permission_store)
    owner = owner or RESERVED_USER_LOCAL
    att_store = attention_store or AttentionStore("", board=task_board_store)
    listing = att_store.list(owner, filter="starred", project=conv.project_id, limit=200)
    plus_rows: list[tuple[float, str, str]] = []
    minus_rows: list[tuple[float, str, str]] = []
    for entry in listing.get("items", []):
        item = entry.get("item")
        if item is None or entry.get("gone") or item.get("progress") not in OPEN_PROGRESS:
            continue
        ref = str(entry["ref"])
        title = str(item.get("title") or ref)
        star_at = float(entry.get("star_at") or 0.0)
        if entry.get("star") == 1:
            plus_rows.append((-star_at, ref, title))
        elif entry.get("star") == -1:
            minus_rows.append((-star_at, ref, title))
    plus_rows.sort()
    minus_rows.sort()
    text = format_star_list(
        [(ref, title) for _, ref, title in plus_rows[:MAX_STAR_LIST_ITEMS]],
        [(ref, title) for _, ref, title in minus_rows[:MAX_STAR_LIST_ITEMS]],
    )
    if text is None:
        return None
    return hub.enqueue(
        owner,
        f"session:{conv.id}",
        "star_list",
        text,
        urgency="normal",
        mode="ride_along",
        dedupe_key=f"star_list:{conv.id}",
        created_actor="system",
        now=now,
    )


def maybe_enqueue_star_list_for_app(
    app_state: Any,
    conv: Conversation | None,
    *,
    owner_id: str | None = None,
) -> Delivery | None:
    """Best-effort star-list enqueue using stores attached to ``app_state``."""
    hub = getattr(app_state, "attention_hub", None)
    board = getattr(app_state, "task_board_store", None)
    if hub is None or board is None or conv is None:
        return None
    try:
        return enqueue_star_list(
            conv,
            hub=hub,
            task_board_store=board,
            conversation_store=getattr(app_state, "conversation_store", None),
            permission_store=getattr(app_state, "permission_store", None),
            owner_id=owner_id,
        )
    except Exception:
        _logger.warning("Could not enqueue star_list for session %s", conv.id, exc_info=True)
        return None


def _coordinator_chain_archived_by_batch(
    conversation_store: ConversationStore,
    coord_id: str,
    archived_ids: set[str],
    *,
    owner: str,
    permission_store: PermissionStore | None = None,
) -> bool:
    """Return True when coord_id's owned successor chain ends archived and intersects batch."""
    cur_id: str | None = coord_id
    visited: list[str] = []
    visited_set: set[str] = set()
    end_conv: Conversation | None = None
    reached_terminal = False
    while cur_id and cur_id not in visited_set and len(visited) < 32:
        visited.append(cur_id)
        visited_set.add(cur_id)
        try:
            conv = conversation_store.get_conversation(uuid_to_bytes(cur_id).hex())
        except (InvalidUuidError, ValueError, SQLAlchemyError):
            return False
        if conv is None:
            return False
        end_conv = conv
        nxt = (conv.labels or {}).get(SUCCEEDED_BY_LABEL_KEY)
        if not isinstance(nxt, str) or not nxt:
            reached_terminal = True
            break
        if nxt in visited_set:
            return False
        cur_id = nxt
    if not reached_terminal or end_conv is None or not (visited_set & archived_ids):
        return False
    if permission_store is not None:
        actual = effective_owner_id(end_conv, conversation_store, permission_store)
        if actual is None:
            if owner != RESERVED_USER_LOCAL:
                return False
        elif actual != owner:
            return False
    return bool(
        end_conv.archived
        or end_conv.archived_at is not None
        or is_session_closed(end_conv.labels, end_conv.title)
    )


def clear_archived_coordinators(
    archived_session_ids: Iterable[str],
    *,
    conversation_store: ConversationStore,
    project_store: ProjectStore | None,
    permission_store: PermissionStore | None = None,
    announce_projects_changed: Callable[[str | None], None] | None = None,
) -> list[str]:
    """Clear ``coordinator_session_id`` on projects whose coordinator chain ended archived."""
    if project_store is None:
        return []
    archived_list = [str(sid) for sid in archived_session_ids if sid]
    archived_set = set(archived_list)
    if not archived_set:
        return []
    cleared: list[str] = []
    checked_projects: set[str] = set()
    for sid in archived_list:
        conv = conversation_store.get_conversation(sid)
        if conv is None or not conv.project_id or conv.project_id in checked_projects:
            continue
        checked_projects.add(conv.project_id)
        owner = (
            effective_owner_id(conv, conversation_store, permission_store) or RESERVED_USER_LOCAL
        )
        project = project_store.get(conv.project_id, user_id=owner)
        if project is None and owner == RESERVED_USER_LOCAL:
            project = project_store.get(conv.project_id, user_id=None)
        if project is None:
            continue
        raw_att = (project.config or {}).get("orchestration", {}).get("attention") or {}
        coord_id = ProjectAttentionSettings.model_validate(raw_att).coordinator_session_id
        if not coord_id:
            continue
        if not _coordinator_chain_archived_by_batch(
            conversation_store,
            coord_id,
            archived_set,
            owner=owner,
            permission_store=permission_store,
        ):
            continue

        def _clear(
            config: dict[str, Any],
            *,
            expected_coord: str = coord_id,
            expected_owner: str = owner,
        ) -> dict[str, Any]:
            current_raw = (config.get("orchestration") or {}).get("attention") or {}
            current_settings = ProjectAttentionSettings.model_validate(current_raw).model_dump()
            if current_settings["coordinator_session_id"] != expected_coord:
                return config
            if not _coordinator_chain_archived_by_batch(
                conversation_store,
                expected_coord,
                archived_set,
                owner=expected_owner,
                permission_store=permission_store,
            ):
                return config
            updated_att = {**current_settings, "coordinator_session_id": None}
            return {
                **config,
                "orchestration": {**(config.get("orchestration") or {}), "attention": updated_att},
            }

        updated = project_store.transform_config(
            project.id,
            user_id=project.user_id,
            expected_revision=None,
            transform=_clear,
        )
        if updated is not None:
            updated_coord = ProjectAttentionSettings.model_validate(
                (updated.config or {}).get("orchestration", {}).get("attention") or {}
            ).coordinator_session_id
            if updated_coord is None:
                cleared.append(project.id)
                if announce_projects_changed is not None:
                    announce_projects_changed(updated.user_id)
    return cleared
