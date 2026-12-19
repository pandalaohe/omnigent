"""Stall nudge and done-unticked evaluators for the attention schedule hub."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import batched
from typing import Any

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.db_models import (
    SqlTaskBoardAttention,
    SqlTaskBoardAttentionEvent,
    SqlTaskBoardItem,
    SqlTaskBoardSource,
    current_workspace_id,
    workspace_scope,
)
from omnigent.server.attention.hub import (
    MAX_DELIVERY_TEXT_LEN,
    AttentionHub,
    bounded_dedupe_key,
)
from omnigent.server.attention.star import _is_owned_live_session, follow_successor
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.task_board.models import (
    OPEN_PROGRESS,
    Report,
    ReportError,
    WriteOutcome,
    utc_text,
    utc_timestamp,
)
from omnigent.server.task_board.references import ItemRef, parse_ref
from omnigent.server.task_board.settings import (
    PersonalAttentionSettings,
    ProjectAttentionSettings,
    normalize_stored_attention,
)
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.task_board_attention_store import AttentionStore
from omnigent.stores.task_board_snapshots import source_pin
from omnigent.stores.task_board_store import TaskBoardStore
from omnigent.util.uuid import parse_uuid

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
    normalized = parse_uuid(project_id) if project_id else None
    if not normalized or project_store is None:
        return ProjectAttentionSettings()
    project = project_store.get(normalized, user_id=owner)
    if project is None and owner == RESERVED_USER_LOCAL:
        project = project_store.get(normalized, user_id=None)
    if project is None:
        return ProjectAttentionSettings()
    raw = (project.config or {}).get("orchestration", {}).get("attention") or {}
    return ProjectAttentionSettings.model_validate(raw)


def _span_session_id(entry: Mapping[str, Any]) -> str | None:
    raw = entry.get("session") or entry.get("session_id")
    if not isinstance(raw, str) or not raw:
        return None
    return raw.removeprefix("session:")


def _work_spans(item: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    worked_by = item.get("omnigent.ai:workedBy")
    if not isinstance(worked_by, list):
        return []
    return [entry for entry in worked_by if isinstance(entry, Mapping)]


def _linked_session_ids(item: Mapping[str, Any]) -> list[str]:
    """Owner session first, then every work-span session, newest span first."""
    linked: list[str] = []
    owner = item.get("omnigent.ai:owner")
    if isinstance(owner, str) and owner.startswith("session:") and owner != "session:":
        linked.append(owner.removeprefix("session:"))
    for sid in _span_sessions_newest_first(item):
        if sid not in linked:
            linked.append(sid)
    return linked


def _span_moment(span: Mapping[str, Any]) -> float:
    """A span's latest readable time (end, else start); 0 when neither parses."""
    for key in ("to", "from"):
        value = span.get(key)
        if isinstance(value, str) and value:
            try:
                return utc_timestamp(value)
            except (TypeError, ValueError):
                continue
    return 0.0


def _span_activity(item: Mapping[str, Any]) -> float:
    """Latest start or end time over the item's work spans; 0 when none parse."""
    latest = 0.0
    for span in _work_spans(item):
        for key in ("to", "from"):
            value = span.get(key)
            if isinstance(value, str) and value:
                try:
                    latest = max(latest, utc_timestamp(value))
                except (TypeError, ValueError):
                    continue
    return latest


def _span_sessions_newest_first(item: Mapping[str, Any]) -> list[str]:
    """Work-span session ids ordered by span time (end, else start), newest first."""
    ordered = sorted(
        ((_span_moment(span), _span_session_id(span)) for span in _work_spans(item)),
        key=lambda pair: pair[0],
        reverse=True,
    )
    return [sid for _, sid in ordered if sid]


def _stall_eligible(item: Mapping[str, Any]) -> bool:
    """Open, present, not waiting on anyone, not explicitly shelved, with a linked session."""
    keywords = item.get("keywords")
    return (
        not item.get("omnigent.ai:gone")
        and item.get("progress") in OPEN_PROGRESS
        and not item.get("omnigent.ai:waiting")
        and not (isinstance(keywords, Mapping) and keywords.get("shelved"))
        and bool(_linked_session_ids(item))
    )


def _prefetch_linked_sessions(
    conversation_store: ConversationStore,
    items: Sequence[Mapping[str, Any]],
    conv_cache: dict[str, Any],
) -> None:
    """Load direct links, including misses, for one owner on one side of the host check."""
    ids = {
        sid
        for item in items
        for raw in _linked_session_ids(item)
        if (sid := parse_uuid(raw)) is not None and sid not in conv_cache
    }
    for chunk in batched(ids, 250):
        try:
            rows = conversation_store.get_conversations(list(chunk))
        except (SQLAlchemyError, ValueError):
            # A bad row must not prevent other items from using the individual lookup.
            continue
        conv_cache.update((sid, rows.get(sid)) for sid in chunk)


def _resolve_live_session(
    conversation_store: ConversationStore,
    session_id: str,
    *,
    owner: str,
    permission_store: PermissionStore | None = None,
    successor_cache: dict[str, str | None] | None = None,
    conv_cache: dict[str, Any] | None = None,
) -> str | None:
    if successor_cache is not None and session_id in successor_cache:
        return successor_cache[session_id]
    conv = None
    if conv_cache and (normalized := parse_uuid(session_id)) and normalized in conv_cache:
        conv = conv_cache[normalized]
        if conv is None:
            return None
    if conv is not None and not (conv.labels or {}).get(SUCCEEDED_BY_LABEL_KEY):
        live = (
            conv.id
            if _is_owned_live_session(owner, conv, conversation_store, permission_store)
            else None
        )
    else:
        # Keep the existing hop limit, cycle handling and final-owner check for successors.
        live = follow_successor(
            conversation_store, session_id, owner=owner, permission_store=permission_store
        )
    if successor_cache is not None:
        successor_cache[session_id] = live
    return live


def _get_cached_conversation(
    conversation_store: ConversationStore,
    session_id: str,
    *,
    conv_cache: dict[str, Any] | None = None,
) -> Any | None:
    if conv_cache is not None and session_id in conv_cache:
        return conv_cache[session_id]
    conv = conversation_store.get_conversation(session_id)
    if conv_cache is not None:
        conv_cache[session_id] = conv
    return conv


def _resolve_owner_or_worker_session(
    owner: str,
    item: Mapping[str, Any],
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    successor_cache: dict[str, str | None] | None = None,
    conv_cache: dict[str, Any] | None = None,
) -> str | None:
    """Resolve item owner session, falling back to newest live workedBy session."""
    for sid in _linked_session_ids(item):
        live = _resolve_live_session(
            conversation_store,
            sid,
            owner=owner,
            permission_store=permission_store,
            successor_cache=successor_cache,
            conv_cache=conv_cache,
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
    successor_cache: dict[str, str | None] | None = None,
    conv_cache: dict[str, Any] | None = None,
) -> str | None:
    # Board metadata can contain external keys as well as Omnigent project IDs.
    group = item.get("omnigent.ai:group")
    group_id = group.get("id") if isinstance(group, Mapping) else None
    for candidate in (item.get("omnigent.ai:project"), group_id):
        if isinstance(candidate, str) and (project_id := parse_uuid(candidate)) is not None:
            return project_id
    for sid in _span_sessions_newest_first(item):
        live = _resolve_live_session(
            conversation_store,
            sid,
            owner=owner,
            permission_store=permission_store,
            successor_cache=successor_cache,
            conv_cache=conv_cache,
        )
        conv = (
            _get_cached_conversation(conversation_store, live, conv_cache=conv_cache)
            if live is not None
            else None
        )
        if conv is not None and conv.project_id:
            return conv.project_id
    return None


def _load_done_unticked_attention_and_close_reasons(
    task_board_store: TaskBoardStore,
    owner: str,
    refs: Sequence[str],
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """Batch-load unticked checklists and close_reason markers without read_committed."""
    if not refs:
        return {}, set()
    ref_list = list(refs)

    def read(session: Any) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
        unticked_by_ref: dict[str, list[dict[str, Any]]] = {}
        unticked_refs: list[str] = []
        for offset in range(0, len(ref_list), 250):
            chunk = ref_list[offset : offset + 250]
            rows = session.scalars(
                select(SqlTaskBoardAttention).where(
                    *task_board_store._scope(SqlTaskBoardAttention, owner),
                    SqlTaskBoardAttention.ref.in_(chunk),
                )
            )
            for row in rows:
                if row.star == -1 or not row.checklist:
                    continue
                unticked = [line for line in row.checklist if not line.get("done")]
                if unticked:
                    unticked_by_ref[row.ref] = unticked
                    unticked_refs.append(row.ref)
        close_reason_refs: set[str] = set()
        for offset in range(0, len(unticked_refs), 250):
            chunk = unticked_refs[offset : offset + 250]
            close_reason_refs.update(
                session.scalars(
                    select(SqlTaskBoardAttentionEvent.ref)
                    .where(
                        *task_board_store._scope(SqlTaskBoardAttentionEvent, owner),
                        SqlTaskBoardAttentionEvent.ref.in_(chunk),
                        SqlTaskBoardAttentionEvent.kind == "close_reason",
                    )
                    .distinct()
                )
            )
        return unticked_by_ref, close_reason_refs

    return task_board_store._read("attention_done_unticked_batch", read)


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
    successor_cache: dict[str, str | None] | None = None,
    conv_cache: dict[str, Any] | None = None,
) -> int:
    """Enqueue at most one windowed ``done_unticked`` wake per completed unticked item."""
    ts = time.time() if now is None else float(now)
    board = attention_store.board if attention_store is not None else task_board_store
    candidates: list[tuple[str, Mapping[str, Any]]] = []
    seen_refs: set[str] = set()
    for item in items:
        if item.get("progress") != "completed" or item.get("omnigent.ai:gone"):
            continue
        source = item.get("omnigent.ai:source")
        uid = item.get("uid")
        if not isinstance(source, str) or not source or not isinstance(uid, str) or not uid:
            continue
        ref = f"{source}/{uid}"
        if ref in seen_refs:
            continue
        try:
            if not isinstance(parse_ref(ref), ItemRef):
                continue
        except ReportError:
            _logger.warning("Could not evaluate done_unticked for %s", ref, exc_info=True)
            continue
        seen_refs.add(ref)
        candidates.append((ref, item))
    if not candidates:
        return 0

    unticked_by_ref, close_reason_refs = _load_done_unticked_attention_and_close_reasons(
        board, owner, [ref for ref, _ in candidates]
    )
    with_unticked = [
        (ref, item, unticked_by_ref[ref])
        for ref, item in candidates
        if ref in unticked_by_ref and ref not in close_reason_refs
    ]
    if not with_unticked:
        return 0

    durable_by_ref = hub.list_durable_events_for_refs(
        owner, [ref for ref, _, _ in with_unticked], kind="done_unticked"
    )
    need_dedupe = [
        (ref, item, unticked, bounded_dedupe_key("done_unticked", ref))
        for ref, item, unticked in with_unticked
        if "done_unticked:once" not in durable_by_ref.get(ref, {})
    ]
    if not need_dedupe:
        return 0

    existing_by_key = hub.get_by_dedupe_keys(owner, [key for _, _, _, key in need_dedupe])
    settings_cache: dict[str | None, ProjectAttentionSettings] = {}
    succ_cache = successor_cache if successor_cache is not None else {}
    conversation_cache = conv_cache if conv_cache is not None else {}
    enqueued = 0
    for ref, item, unticked, dedupe_key in need_dedupe:
        try:
            existing_deliv = existing_by_key.get(dedupe_key)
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
            project_id = _item_project_id(
                owner,
                item,
                conversation_store=conversation_store,
                permission_store=permission_store,
                successor_cache=succ_cache,
                conv_cache=conversation_cache,
            )
            if project_id not in settings_cache:
                settings_cache[project_id] = _project_attention_settings(
                    project_store, owner, project_id
                )
            if not settings_cache[project_id].done_unticked_nudge:
                continue
            target_sid = _resolve_owner_or_worker_session(
                owner,
                item,
                conversation_store=conversation_store,
                permission_store=permission_store,
                successor_cache=succ_cache,
                conv_cache=conversation_cache,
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


def _visible_source_ids(
    session: Any,
    task_board_store: TaskBoardStore,
    owner: str,
    source_ids: Collection[str] | None = None,
) -> list[str]:
    """Published, non-shadow source ids, read as scalars so snapshot payloads stay unread."""
    stmt = select(
        SqlTaskBoardSource.source_id,
        SqlTaskBoardSource.snapshot_state["shadow"].as_boolean(),
        SqlTaskBoardSource.snapshot_state["phase"].as_string(),
    ).where(
        *task_board_store._scope(SqlTaskBoardSource, owner),
        SqlTaskBoardSource.source_id != "",
    )
    if source_ids is not None:
        stmt = stmt.where(SqlTaskBoardSource.source_id.in_(sorted(set(source_ids))))
    return [
        source_id
        for source_id, shadow, phase in session.execute(stmt)
        if not shadow and phase != "staging"
    ]


def _load_open_linked_items(
    task_board_store: TaskBoardStore,
    owner: str,
    *,
    refs: Collection[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Load non-gone open items linked to a session (owner or work span) from visible sources."""
    if refs is not None and not refs:
        return []

    def read(session: Any) -> list[dict[str, Any]]:
        visible = _visible_source_ids(
            session,
            task_board_store,
            owner,
            None if refs is None else {source_id for source_id, _ in refs},
        )
        if not visible:
            return []
        base_stmt = select(SqlTaskBoardItem).where(
            *task_board_store._scope(SqlTaskBoardItem, owner),
            SqlTaskBoardItem.source_id.in_(visible),
            SqlTaskBoardItem.progress.in_(OPEN_PROGRESS),
            SqlTaskBoardItem.gone_at.is_(None),
        )
        if refs is None:
            rows = list(session.scalars(base_stmt))
        else:
            rows = []
            identities = sorted(refs)
            for offset in range(0, len(identities), 250):
                chunk = identities[offset : offset + 250]
                rows.extend(
                    session.scalars(
                        base_stmt.where(
                            or_(
                                *(
                                    and_(
                                        SqlTaskBoardItem.source_id == source_id,
                                        SqlTaskBoardItem.uid == uid,
                                    )
                                    for source_id, uid in chunk
                                )
                            )
                        )
                    )
                )
        items: list[dict[str, Any]] = []
        for row in rows:
            if not _linked_session_ids(row.body):
                continue
            item: dict[str, Any] = {
                **row.body,
                "uid": row.uid,
                "progress": row.progress,
                "omnigent.ai:source": row.source_id,
            }
            item.pop("omnigent.ai:gone", None)
            items.append(item)
        return items

    return task_board_store._read("attention_stall_open_linked_items", read)


_INDEX_REBUILD_SECONDS = 3600.0
# Re-read rows written just before the previous refresh whose commit landed after it.
_INDEX_OVERLAP_SECONDS = 120.0


@dataclass
class _OwnerStallCandidates:
    refs: set[tuple[str, str]] = field(default_factory=set)
    sources: frozenset[str] = frozenset()
    watermark: float = 0.0
    rebuilt_at: float = 0.0


class StallCandidateIndex:
    """Per-(workspace, owner) refs of open items linked to a session, kept between ticks.

    The first refresh and an hourly safety net load every open row; other refreshes read only
    rows changed since the previous one, plus the open rows of a source that just became
    visible, so a tick's reads follow what changed rather than how many tasks exist.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        overlap_seconds: float = _INDEX_OVERLAP_SECONDS,
    ) -> None:
        self._clock = clock
        self._overlap = overlap_seconds
        self._lock = threading.Lock()
        self._owners: dict[tuple[int, str], _OwnerStallCandidates] = {}

    def refresh(
        self, task_board_store: TaskBoardStore, workspace_id: int, owner: str
    ) -> set[tuple[str, str]]:
        """Bring the owner's candidates up to date and return a copy of them."""

        with self._lock:
            started = self._clock()
            key = (workspace_id, owner)
            state = self._owners.get(key)
            full = state is None or started - state.rebuilt_at >= _INDEX_REBUILD_SECONDS
            if state is None or full:
                state = _OwnerStallCandidates(rebuilt_at=started)

            def read(session: Any) -> tuple[frozenset[str], list[SqlTaskBoardItem]]:
                visible = frozenset(_visible_source_ids(session, task_board_store, owner))
                scope = (
                    *task_board_store._scope(SqlTaskBoardItem, owner),
                    SqlTaskBoardItem.source_id.in_(sorted(visible)),
                )
                open_rows = (
                    SqlTaskBoardItem.progress.in_(OPEN_PROGRESS),
                    SqlTaskBoardItem.gone_at.is_(None),
                )
                if not visible:
                    return visible, []
                if full:
                    return visible, list(
                        session.scalars(select(SqlTaskBoardItem).where(*scope, *open_rows))
                    )
                rows = list(
                    session.scalars(
                        select(SqlTaskBoardItem).where(
                            *scope, SqlTaskBoardItem.changed_at >= state.watermark
                        )
                    )
                )
                appeared = sorted(visible - state.sources)
                if appeared:
                    rows.extend(
                        session.scalars(
                            select(SqlTaskBoardItem).where(
                                *task_board_store._scope(SqlTaskBoardItem, owner),
                                SqlTaskBoardItem.source_id.in_(appeared),
                                *open_rows,
                            )
                        )
                    )
                return visible, rows

            visible, rows = task_board_store._read("attention_stall_candidate_refresh", read)
            state.refs = {ref for ref in state.refs if ref[0] in visible}
            for row in rows:
                ref = (row.source_id, row.uid)
                if row.gone_at is None and _stall_eligible({**row.body, "progress": row.progress}):
                    state.refs.add(ref)
                else:
                    state.refs.discard(ref)
            state.sources = visible
            state.watermark = started - self._overlap
            self._owners[key] = state
            return set(state.refs)


def _load_completed_items_by_refs(
    task_board_store: TaskBoardStore,
    owner: str,
    refs: Collection[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Load non-gone completed items for ``refs`` from visible published sources."""
    if not refs:
        return []

    def read(session: Any) -> list[dict[str, Any]]:
        visible = _visible_source_ids(
            session,
            task_board_store,
            owner,
            None if refs is None else {source_id for source_id, _ in refs},
        )
        if not visible:
            return []
        base_stmt = select(SqlTaskBoardItem).where(
            *task_board_store._scope(SqlTaskBoardItem, owner),
            SqlTaskBoardItem.source_id.in_(visible),
            SqlTaskBoardItem.progress == "completed",
            SqlTaskBoardItem.gone_at.is_(None),
        )
        rows: list[SqlTaskBoardItem] = []
        identities = sorted(refs)
        for offset in range(0, len(identities), 250):
            chunk = identities[offset : offset + 250]
            rows.extend(
                session.scalars(
                    base_stmt.where(
                        or_(
                            *(
                                and_(
                                    SqlTaskBoardItem.source_id == source_id,
                                    SqlTaskBoardItem.uid == uid,
                                )
                                for source_id, uid in chunk
                            )
                        )
                    )
                )
            )
        items: list[dict[str, Any]] = []
        for row in rows:
            item: dict[str, Any] = {
                **row.body,
                "uid": row.uid,
                "progress": row.progress,
                "omnigent.ai:source": row.source_id,
            }
            item.pop("omnigent.ai:gone", None)
            items.append(item)
        return items

    return task_board_store._read("attention_done_unticked_items", read)


def _load_stall_attention_by_refs(
    task_board_store: TaskBoardStore,
    owner: str,
    refs: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Batch-load star/snooze/expected_by fields for qualified refs without read_committed."""
    if not refs:
        return {}
    ref_list = list(refs)

    def read(session: Any) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for offset in range(0, len(ref_list), 250):
            chunk = ref_list[offset : offset + 250]
            for row in session.scalars(
                select(SqlTaskBoardAttention).where(
                    *task_board_store._scope(SqlTaskBoardAttention, owner),
                    SqlTaskBoardAttention.ref.in_(chunk),
                )
            ):
                result[row.ref] = {
                    "ref": row.ref,
                    "star": row.star,
                    "snooze_until": row.snooze_until,
                    "expected_by": row.expected_by,
                }
        return result

    return task_board_store._read("attention_stall_attention_batch", read)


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
    open_items: Sequence[Mapping[str, Any]] | None = None,
    now: float | None = None,
    successor_cache: dict[str, str | None] | None = None,
    conv_cache: dict[str, Any] | None = None,
) -> int:
    """Evaluate open items linked to sessions for stalls and enqueue bounded windowed nudges."""
    ts = time.time() if now is None else float(now)
    board = attention_store.board if attention_store is not None else task_board_store
    items = (
        list(open_items)
        if open_items is not None
        else _load_open_linked_items(task_board_store, owner)
    )
    if not items:
        return 0

    candidates: list[tuple[str, Mapping[str, Any], str, float]] = []
    seen_refs: set[str] = set()
    succ_cache = successor_cache if successor_cache is not None else {}
    conversation_cache = conv_cache if conv_cache is not None else {}
    for item in items:
        if not _stall_eligible(item):
            continue
        ref = f"{item['omnigent.ai:source']}/{item['uid']}"
        if ref in seen_refs:
            continue
        # Activity covers the item, its work spans and every linked live session; any
        # linked session still working means the task is not stalled.
        try:
            item_updated = utc_timestamp(item["updated"]) if item.get("updated") else 0.0
        except (TypeError, ValueError):
            _logger.warning("Skipping stall candidate %s with an unreadable update time", ref)
            continue
        last_activity = max(item_updated, _span_activity(item))
        live_sids: list[str] = []
        busy = False
        for raw_sid in _linked_session_ids(item):
            live_sid = _resolve_live_session(
                conversation_store,
                raw_sid,
                owner=owner,
                permission_store=permission_store,
                successor_cache=succ_cache,
                conv_cache=conversation_cache,
            )
            if live_sid is None or live_sid in live_sids:
                continue
            conv = _get_cached_conversation(
                conversation_store, live_sid, conv_cache=conversation_cache
            )
            if conv is None:
                continue
            if (
                conv.live_status in {"running", "waiting"}
                or conv.background_work_running
                or conv.pending_elicitation_count
            ):
                busy = True
                break
            live_sids.append(live_sid)
            last_activity = max(last_activity, float(conv.updated_at or 0))
        if busy or not live_sids:
            continue
        target_sid = live_sids[0]
        if allowed_session_ids is not None and target_sid not in allowed_session_ids:
            continue
        seen_refs.add(ref)
        candidates.append((ref, item, target_sid, last_activity))
    if not candidates:
        return 0

    att_by_ref = _load_stall_attention_by_refs(board, owner, [ref for ref, _, _, _ in candidates])
    settings_cache: dict[str | None, ProjectAttentionSettings] = {}
    due_candidates: list[
        tuple[
            str, Mapping[str, Any], str, ProjectAttentionSettings, float, float, float | None, bool
        ]
    ] = []
    for ref, item, live_sid, last_activity in candidates:
        try:
            att = att_by_ref.get(ref) or {
                "ref": ref,
                "star": 0,
                "snooze_until": None,
                "expected_by": None,
            }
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
                successor_cache=succ_cache,
                conv_cache=conversation_cache,
            )
            if project_id not in settings_cache:
                settings_cache[project_id] = _project_attention_settings(
                    project_store, owner, project_id
                )
            settings = settings_cache[project_id]
            if settings.stall_after_minutes <= 0 or settings.max_nudges <= 0:
                continue
            interval = settings.stall_after_minutes * 60.0
            elapsed = ts - last_activity
            expected = AttentionStore.effective_expected_by(att, dict(item), settings.model_dump())
            overdue = expected is not None and ts >= expected
            if elapsed < interval and not overdue:
                continue
            due_candidates.append(
                (ref, item, live_sid, settings, interval, elapsed, expected, overdue)
            )
        except Exception:
            _logger.warning("Could not evaluate stall nudge for %s", ref, exc_info=True)
    if not due_candidates:
        return 0

    window_minutes = _personal_window_minutes(user_preferences_store, owner)
    durable_by_ref = hub.list_durable_events_for_refs(
        owner, [entry[0] for entry in due_candidates], kind="stall_nudge"
    )
    missing_dedupe_keys: list[str] = []
    for ref, _, _, settings, _, _, _, _ in due_candidates:
        durable = durable_by_ref.get(ref, {})
        for n in range(1, settings.max_nudges + 1):
            if f"stall:{n}" not in durable:
                missing_dedupe_keys.append(bounded_dedupe_key("stall", ref, str(n)))
    existing_by_key = (
        hub.get_by_dedupe_keys(owner, missing_dedupe_keys) if missing_dedupe_keys else {}
    )

    enqueued = 0
    for ref, item, live_sid, settings, interval, elapsed, expected, overdue in due_candidates:
        try:
            # Find next unissued nudge in 1..max_nudges using durable ledger + deliveries.
            durable = durable_by_ref.get(ref, {})
            next_nudge: int | None = None
            prev_created_at: float | None = None
            for n in range(1, settings.max_nudges + 1):
                marker = durable.get(f"stall:{n}")
                if marker is not None:
                    prev_created_at = marker[0]
                    continue
                existing = existing_by_key.get(bounded_dedupe_key("stall", ref, str(n)))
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
    # Every item belongs to a source row, so the small source table names every board owner.
    def read(session: Any) -> list[tuple[int, str]]:
        stmt = (
            select(SqlTaskBoardSource.workspace_id, SqlTaskBoardSource.owner_id)
            .where(SqlTaskBoardSource.source_id != "")
            .distinct()
        )
        if not all_workspaces:
            stmt = stmt.where(SqlTaskBoardSource.workspace_id == current_workspace_id())
        return [(int(ws), str(owner)) for ws, owner in session.execute(stmt).all()]

    return task_board_store._read("attention_stall_owners", read)


def _completed_unticked_refs(
    task_board_store: TaskBoardStore,
    owner: str,
) -> list[tuple[str, str]]:
    def read(session: Any) -> list[tuple[str, str]]:
        already_handled = exists(
            select(1).where(
                SqlTaskBoardAttentionEvent.workspace_id == SqlTaskBoardAttention.workspace_id,
                SqlTaskBoardAttentionEvent.owner_id == SqlTaskBoardAttention.owner_id,
                SqlTaskBoardAttentionEvent.ref == SqlTaskBoardAttention.ref,
                or_(
                    and_(
                        SqlTaskBoardAttentionEvent.kind == "done_unticked",
                        SqlTaskBoardAttentionEvent.event_id == "done_unticked:once",
                    ),
                    SqlTaskBoardAttentionEvent.kind == "close_reason",
                ),
            )
        )
        rows = session.scalars(
            select(SqlTaskBoardAttention).where(
                *task_board_store._scope(SqlTaskBoardAttention, owner),
                SqlTaskBoardAttention.star != -1,
                ~already_handled,
            )
        )
        refs: list[tuple[str, str]] = []
        for row in rows:
            if not row.checklist:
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
    candidate_index: StallCandidateIndex | None = None,
) -> dict[str, int]:
    """Run stall and done-unticked evaluators across board owners on the dispatcher tick.

    ``candidate_index`` keeps each owner's stall candidates between ticks so a tick reads only
    rows changed since the last one; without it every call starts from a full load.
    """
    if task_board_store is None:
        return {"stalls_enqueued": 0, "done_unticked_enqueued": 0}
    index = candidate_index if candidate_index is not None else StallCandidateIndex()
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
        ) -> tuple[dict[str, str], dict[tuple[str, str], str], dict[tuple[str, str], str]]:
            with workspace_scope(ws):
                candidate_refs = index.refresh(task_board_store, ws, own)
                open_items = (
                    _load_open_linked_items(task_board_store, own, refs=candidate_refs)
                    if candidate_refs
                    else []
                )
                keys: dict[str, str] = {}
                successor_cache: dict[str, str | None] = {}
                conv_cache: dict[str, Any] = {}
                _prefetch_linked_sessions(conversation_store, open_items, conv_cache)
                open_ref_to_sid: dict[tuple[str, str], str] = {}
                for item in open_items:
                    if not _stall_eligible(item):
                        continue
                    try:
                        live = _resolve_owner_or_worker_session(
                            own,
                            item,
                            conversation_store=conversation_store,
                            permission_store=permission_store,
                            successor_cache=successor_cache,
                            conv_cache=conv_cache,
                        )
                        if live is not None:
                            if live not in keys:
                                keys[live] = target_host_key(ws, f"session:{live}")
                            open_ref_to_sid[(item["omnigent.ai:source"], item["uid"])] = live
                    except Exception:
                        _logger.warning(
                            "Skipping malformed stall candidate %r",
                            item.get("uid"),
                            exc_info=True,
                        )
                unticked_refs = _completed_unticked_refs(task_board_store, own)
                completed_ref_to_sid: dict[tuple[str, str], str] = {}
                if unticked_refs:
                    loaded = _load_completed_items_by_refs(
                        task_board_store, own, set(unticked_refs)
                    )
                    _prefetch_linked_sessions(conversation_store, loaded, conv_cache)
                    for item in loaded:
                        try:
                            live = _resolve_owner_or_worker_session(
                                own,
                                item,
                                conversation_store=conversation_store,
                                permission_store=permission_store,
                                successor_cache=successor_cache,
                                conv_cache=conv_cache,
                            )
                            if live is not None:
                                if live not in keys:
                                    keys[live] = target_host_key(ws, f"session:{live}")
                                completed_ref_to_sid[(item["omnigent.ai:source"], item["uid"])] = (
                                    live
                                )
                        except Exception:
                            _logger.warning(
                                "Skipping malformed done_unticked candidate %r",
                                item.get("uid"),
                                exc_info=True,
                            )
                return keys, open_ref_to_sid, completed_ref_to_sid

        session_keys, open_ref_to_sid, completed_ref_to_sid = await asyncio.to_thread(
            _candidate_sessions
        )
        if not session_keys:
            continue
        owned = set(await owned_hosts(sorted(set(session_keys.values()))))
        allowed_sids = {sid for sid, key in session_keys.items() if key in owned}
        if not allowed_sids:
            continue

        owned_open_refs = {ref for ref, sid in open_ref_to_sid.items() if sid in allowed_sids}
        owned_completed_refs = {
            ref for ref, sid in completed_ref_to_sid.items() if sid in allowed_sids
        }
        if not owned_open_refs and not owned_completed_refs:
            continue

        def _run_owner(
            ws: int = ws_id,
            own: str = owner,
            allowed: set[str] = allowed_sids,
            open_refs: set[tuple[str, str]] = owned_open_refs,
            completed_refs: set[tuple[str, str]] = owned_completed_refs,
        ) -> tuple[int, int]:
            with workspace_scope(ws):
                # Revalidate narrowed candidates after awaiting owned_hosts so items closed
                # or reassigned during host resolution are not nudged from stale state.
                post_succ_cache: dict[str, str | None] = {}
                post_conv_cache: dict[str, Any] = {}
                fresh_open = (
                    _load_open_linked_items(task_board_store, own, refs=open_refs)
                    if open_refs
                    else []
                )
                _prefetch_linked_sessions(conversation_store, fresh_open, post_conv_cache)
                stalled = (
                    evaluate_stalls_for_owner(
                        own,
                        hub=hub,
                        task_board_store=task_board_store,
                        attention_store=att_store,
                        project_store=project_store,
                        conversation_store=conversation_store,
                        permission_store=permission_store,
                        user_preferences_store=user_preferences_store,
                        allowed_session_ids=allowed,
                        open_items=fresh_open,
                        now=now,
                        successor_cache=post_succ_cache,
                        conv_cache=post_conv_cache,
                    )
                    if fresh_open
                    else 0
                )
                done_u = 0
                if completed_refs:
                    fresh_completed = _load_completed_items_by_refs(
                        task_board_store, own, completed_refs
                    )
                    _prefetch_linked_sessions(conversation_store, fresh_completed, post_conv_cache)
                    owned_completed = [
                        item
                        for item in fresh_completed
                        if _resolve_owner_or_worker_session(
                            own,
                            item,
                            conversation_store=conversation_store,
                            permission_store=permission_store,
                            successor_cache=post_succ_cache,
                            conv_cache=post_conv_cache,
                        )
                        in allowed
                    ]
                    if owned_completed:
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
                            successor_cache=post_succ_cache,
                            conv_cache=post_conv_cache,
                        )
                return stalled, done_u

        stalled_n, done_n = await asyncio.to_thread(_run_owner)
        stalls_total += stalled_n
        done_unticked_total += done_n

    return {
        "stalls_enqueued": stalls_total,
        "done_unticked_enqueued": done_unticked_total,
    }


@dataclass
class _StagedSnapshotDelta:
    min_changed_at: float | None = None
    explicit_uids: set[str] = field(default_factory=set)
    fallback_snapshot_uids: bool = False


@dataclass
class _PendingSourceEval:
    workspace_id: int
    owner: str
    source_id: str
    task_board_store: TaskBoardStore
    hub: AttentionHub
    reminders: Any
    conversation_store: ConversationStore
    permission_store: PermissionStore | None = None
    project_store: ProjectStore | None = None
    inbox_item_store: Any | None = None
    user_preferences_store: Any | None = None
    min_changed_at: float | None = None
    explicit_uids: set[str] = field(default_factory=set)
    fallback_snapshot_uids: bool = False
    retries: int = 0

    def merge_delta(
        self,
        *,
        min_changed_at: float | None,
        explicit_uids: Collection[str],
        fallback_snapshot_uids: bool,
    ) -> None:
        if min_changed_at is not None:
            self.min_changed_at = (
                min_changed_at
                if self.min_changed_at is None
                else min(self.min_changed_at, min_changed_at)
            )
        if explicit_uids:
            self.explicit_uids.update(explicit_uids)
        if fallback_snapshot_uids:
            self.fallback_snapshot_uids = True


def _load_changed_source_items(
    task_board_store: TaskBoardStore,
    owner: str,
    source_id: str,
    *,
    min_changed_at: float | None,
    explicit_uids: Collection[str],
    fallback_snapshot_uids: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Load only changed rows for one published source without calling ``read_committed``."""

    def read(session: Any) -> tuple[list[dict[str, Any]], bool]:
        source = session.scalar(
            select(SqlTaskBoardSource).where(
                *task_board_store._scope(SqlTaskBoardSource, owner),
                SqlTaskBoardSource.source_id == source_id,
            )
        )
        if source is None:
            return [], False
        if source_pin(source)["phase"] == "staging":
            return [], True

        rows_by_uid: dict[str, SqlTaskBoardItem] = {}
        if min_changed_at is not None:
            for row in session.scalars(
                select(SqlTaskBoardItem).where(
                    *task_board_store._scope(SqlTaskBoardItem, owner),
                    SqlTaskBoardItem.source_id == source_id,
                    SqlTaskBoardItem.changed_at >= min_changed_at,
                )
            ):
                rows_by_uid[row.uid] = row

        uids_to_fetch = set(explicit_uids)
        if fallback_snapshot_uids:
            snap_uids = (source.snapshot_state or {}).get("uids")
            if isinstance(snap_uids, list):
                uids_to_fetch.update(uid for uid in snap_uids if isinstance(uid, str))

        missing_uids = sorted(uids_to_fetch - set(rows_by_uid))
        for offset in range(0, len(missing_uids), 250):
            chunk = missing_uids[offset : offset + 250]
            for row in session.scalars(
                select(SqlTaskBoardItem).where(
                    *task_board_store._scope(SqlTaskBoardItem, owner),
                    SqlTaskBoardItem.source_id == source_id,
                    SqlTaskBoardItem.uid.in_(chunk),
                )
            ):
                rows_by_uid[row.uid] = row

        items: list[dict[str, Any]] = []
        for row in rows_by_uid.values():
            item: dict[str, Any] = {
                **row.body,
                "uid": row.uid,
                "progress": row.progress,
                "omnigent.ai:source": row.source_id,
            }
            if row.gone_at is not None:
                item["omnigent.ai:gone"] = {"at": utc_text(row.gone_at)}
            else:
                item.pop("omnigent.ai:gone", None)
            items.append(item)
        return items, False

    return task_board_store._read("attention_report_changed_items", read)


class SourceReportAttentionEvaluator:
    """Coalesced per-(owner, source) background attention evaluator off the request path."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._pending: dict[tuple[int, str, str], _PendingSourceEval] = {}
        self._scheduled: set[tuple[int, str, str]] = set()
        self._staged: dict[tuple[int, str, str, str], _StagedSnapshotDelta] = {}
        self._deferred_while_staging: dict[tuple[int, str, str], _StagedSnapshotDelta] = {}
        self._published_seq: dict[tuple[int, str, str], int] = {}
        self._last_published_snap_id: dict[tuple[int, str, str], str] = {}
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False
        self._draining = False

    def record_report_outcome(
        self,
        *,
        workspace_id: int,
        owner: str,
        source_id: str,
        report: Report,
        outcome: WriteOutcome,
        write_timestamp: float,
        task_board_store: TaskBoardStore,
        hub: AttentionHub,
        reminders: Any,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None = None,
        project_store: ProjectStore | None = None,
        inbox_item_store: Any | None = None,
        user_preferences_store: Any | None = None,
    ) -> bool:
        """Record a committed or staged report delta; schedule one coalesced job when published."""
        display = (report.group or {}).get("omnigent.ai:sourceDisplay")
        header = display.get("snapshot") if isinstance(display, Mapping) else None
        key = (workspace_id, owner, source_id)
        min_changed_at: float | None = None
        explicit_uids: set[str] = set()
        fallback_snapshot_uids = False

        if isinstance(header, Mapping):
            operation = header.get("operation")
            snap_id = str(header.get("id") or "")
            stage_key = (workspace_id, owner, source_id, snap_id)
            with self._lock:
                if self._closed:
                    return False
                if operation == "begin":
                    if stage_key in self._staged:
                        return False
                    for existing in [k for k in self._staged if k[:3] == key]:
                        self._staged.pop(existing, None)
                    self._staged[stage_key] = _StagedSnapshotDelta()
                    return False
                if operation == "append":
                    staged = self._staged.get(stage_key)
                    if staged is None:
                        staged = _StagedSnapshotDelta(fallback_snapshot_uids=True)
                        self._staged[stage_key] = staged
                    removed = header.get("removedUids")
                    if isinstance(removed, list):
                        staged.explicit_uids.update(uid for uid in removed if isinstance(uid, str))
                    if outcome.applied > 0 or outcome.returned > 0:
                        if (
                            outcome.unchanged == 0
                            and not outcome.held
                            and len(report.tasks) <= 250
                        ):
                            staged.explicit_uids.update(
                                task["uid"]
                                for task in report.tasks
                                if isinstance(task.get("uid"), str)
                            )
                        else:
                            ts = write_timestamp - 1e-6
                            staged.min_changed_at = (
                                ts
                                if staged.min_changed_at is None
                                else min(staged.min_changed_at, ts)
                            )
                    return False
                if operation != "publish":
                    return False
                if snap_id and self._last_published_snap_id.get(key) == snap_id:
                    return False
                if snap_id:
                    self._last_published_snap_id[key] = snap_id
                self._published_seq[key] = self._published_seq.get(key, 0) + 1
                staged = self._staged.pop(stage_key, None)
                if staged is None:
                    fallback_snapshot_uids = True
                else:
                    min_changed_at = staged.min_changed_at
                    explicit_uids = set(staged.explicit_uids)
                    fallback_snapshot_uids = staged.fallback_snapshot_uids
                deferred = self._deferred_while_staging.pop(key, None)
                if deferred is not None:
                    if deferred.min_changed_at is not None:
                        min_changed_at = (
                            deferred.min_changed_at
                            if min_changed_at is None
                            else min(min_changed_at, deferred.min_changed_at)
                        )
                    explicit_uids.update(deferred.explicit_uids)
                    fallback_snapshot_uids = (
                        fallback_snapshot_uids or deferred.fallback_snapshot_uids
                    )
                if min_changed_at is None and not explicit_uids and not fallback_snapshot_uids:
                    return False
                return self._enqueue_locked(
                    key,
                    task_board_store=task_board_store,
                    hub=hub,
                    reminders=reminders,
                    conversation_store=conversation_store,
                    permission_store=permission_store,
                    project_store=project_store,
                    inbox_item_store=inbox_item_store,
                    user_preferences_store=user_preferences_store,
                    min_changed_at=min_changed_at,
                    explicit_uids=explicit_uids,
                    fallback_snapshot_uids=fallback_snapshot_uids,
                )

        if outcome.applied == 0 and outcome.returned == 0 and outcome.gone == 0:
            return False
        if (
            outcome.gone == 0
            and outcome.unchanged == 0
            and not outcome.held
            and len(report.tasks) <= 250
        ):
            explicit_uids = {
                task["uid"] for task in report.tasks if isinstance(task.get("uid"), str)
            }
        else:
            min_changed_at = write_timestamp - 1e-6

        with self._lock:
            if self._closed:
                return False
            deferred = self._deferred_while_staging.pop(key, None)
            if deferred is not None:
                if deferred.min_changed_at is not None:
                    min_changed_at = (
                        deferred.min_changed_at
                        if min_changed_at is None
                        else min(min_changed_at, deferred.min_changed_at)
                    )
                explicit_uids.update(deferred.explicit_uids)
                fallback_snapshot_uids = deferred.fallback_snapshot_uids
            return self._enqueue_locked(
                key,
                task_board_store=task_board_store,
                hub=hub,
                reminders=reminders,
                conversation_store=conversation_store,
                permission_store=permission_store,
                project_store=project_store,
                inbox_item_store=inbox_item_store,
                user_preferences_store=user_preferences_store,
                min_changed_at=min_changed_at,
                explicit_uids=explicit_uids,
                fallback_snapshot_uids=fallback_snapshot_uids,
            )

    def _enqueue_locked(
        self,
        key: tuple[int, str, str],
        *,
        task_board_store: TaskBoardStore,
        hub: AttentionHub,
        reminders: Any,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None,
        project_store: ProjectStore | None,
        inbox_item_store: Any | None,
        user_preferences_store: Any | None,
        min_changed_at: float | None,
        explicit_uids: Collection[str],
        fallback_snapshot_uids: bool,
    ) -> bool:
        ws_id, owner, source_id = key
        existing = self._pending.get(key)
        if existing is None:
            self._pending[key] = _PendingSourceEval(
                workspace_id=ws_id,
                owner=owner,
                source_id=source_id,
                task_board_store=task_board_store,
                hub=hub,
                reminders=reminders,
                conversation_store=conversation_store,
                permission_store=permission_store,
                project_store=project_store,
                inbox_item_store=inbox_item_store,
                user_preferences_store=user_preferences_store,
                min_changed_at=min_changed_at,
                explicit_uids=set(explicit_uids),
                fallback_snapshot_uids=fallback_snapshot_uids,
            )
        else:
            existing.task_board_store = task_board_store
            existing.hub = hub
            existing.reminders = reminders
            existing.conversation_store = conversation_store
            existing.permission_store = permission_store
            existing.project_store = project_store
            existing.inbox_item_store = inbox_item_store
            existing.user_preferences_store = user_preferences_store
            existing.merge_delta(
                min_changed_at=min_changed_at,
                explicit_uids=explicit_uids,
                fallback_snapshot_uids=fallback_snapshot_uids,
            )
        if key not in self._scheduled:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="attention-report"
                )
            self._scheduled.add(key)
            self._executor.submit(self._run_key, key)
        return True

    def clear_source(self, workspace_id: int, owner: str, source_id: str) -> None:
        """Drop staged and deferred deltas when a source is deleted."""
        key = (workspace_id, owner, source_id)
        with self._lock:
            for existing in [k for k in self._staged if k[:3] == key]:
                self._staged.pop(existing, None)
            self._deferred_while_staging.pop(key, None)
            self._last_published_snap_id.pop(key, None)
            self._pending.pop(key, None)

    def _run_key(self, key: tuple[int, str, str]) -> None:
        try:
            while True:
                with self._lock:
                    if self._closed and not self._draining:
                        self._pending.pop(key, None)
                        self._scheduled.discard(key)
                        if not self._scheduled and not self._pending:
                            self._idle.notify_all()
                        return
                    batch = self._pending.pop(key, None)
                    if batch is None:
                        self._scheduled.discard(key)
                        if not self._scheduled and not self._pending:
                            self._idle.notify_all()
                        return
                    pub_seq = self._published_seq.get(key, 0)
                try:
                    self._evaluate_batch(batch, pub_seq=pub_seq)
                except Exception:
                    _logger.warning(
                        "Background report attention evaluation failed for %s/%s",
                        batch.owner,
                        batch.source_id,
                        exc_info=True,
                    )
                    if batch.retries < 1:
                        with self._lock:
                            if not self._closed or self._draining:
                                existing = self._pending.get(key)
                                if existing is None:
                                    batch.retries += 1
                                    self._pending[key] = batch
                                else:
                                    existing.retries = max(existing.retries, batch.retries + 1)
                                    existing.merge_delta(
                                        min_changed_at=batch.min_changed_at,
                                        explicit_uids=batch.explicit_uids,
                                        fallback_snapshot_uids=batch.fallback_snapshot_uids,
                                    )
        except BaseException:
            with self._lock:
                self._scheduled.discard(key)
                if not self._closed and key in self._pending and self._executor is not None:
                    self._scheduled.add(key)
                    self._executor.submit(self._run_key, key)
                elif not self._scheduled and not self._pending:
                    self._idle.notify_all()
            raise

    def _evaluate_batch(self, batch: _PendingSourceEval, *, pub_seq: int = 0) -> None:
        from omnigent.server.attention.conditions import evaluate_item_conditions

        with workspace_scope(batch.workspace_id):
            changed, staging = _load_changed_source_items(
                batch.task_board_store,
                batch.owner,
                batch.source_id,
                min_changed_at=batch.min_changed_at,
                explicit_uids=batch.explicit_uids,
                fallback_snapshot_uids=batch.fallback_snapshot_uids,
            )
            if staging:
                key = (batch.workspace_id, batch.owner, batch.source_id)
                with self._lock:
                    if not self._closed:
                        if self._published_seq.get(key, 0) != pub_seq:
                            existing = self._pending.get(key)
                            if existing is None:
                                self._pending[key] = batch
                            else:
                                existing.merge_delta(
                                    min_changed_at=batch.min_changed_at,
                                    explicit_uids=batch.explicit_uids,
                                    fallback_snapshot_uids=batch.fallback_snapshot_uids,
                                )
                        else:
                            deferred = self._deferred_while_staging.setdefault(
                                key, _StagedSnapshotDelta()
                            )
                            if batch.min_changed_at is not None:
                                deferred.min_changed_at = (
                                    batch.min_changed_at
                                    if deferred.min_changed_at is None
                                    else min(deferred.min_changed_at, batch.min_changed_at)
                                )
                            deferred.explicit_uids.update(batch.explicit_uids)
                            deferred.fallback_snapshot_uids = (
                                deferred.fallback_snapshot_uids or batch.fallback_snapshot_uids
                            )
                return
            if not changed:
                return
            items_by_ref = {f"{batch.source_id}/{item['uid']}": item for item in changed}
            att_store = AttentionStore("", board=batch.task_board_store)
            evaluate_item_conditions(
                batch.owner,
                list(items_by_ref),
                reminders=batch.reminders,
                task_board_store=batch.task_board_store,
                attention_store=att_store,
                conversation_store=batch.conversation_store,
                permission_store=batch.permission_store,
                project_store=batch.project_store,
                inbox_item_store=batch.inbox_item_store,
                user_preferences_store=batch.user_preferences_store,
                kinds=("item_closed", "item_progress"),
                items_by_ref=items_by_ref,
            )
            completed = [
                item
                for item in changed
                if item.get("progress") == "completed" and not item.get("omnigent.ai:gone")
            ]
            if completed:
                evaluate_done_unticked_for_items(
                    batch.owner,
                    completed,
                    hub=batch.hub,
                    task_board_store=batch.task_board_store,
                    attention_store=att_store,
                    project_store=batch.project_store,
                    conversation_store=batch.conversation_store,
                    permission_store=batch.permission_store,
                    window_minutes=_personal_window_minutes(
                        batch.user_preferences_store, batch.owner
                    ),
                )

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait until all queued and running report evaluations finish."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            while self._scheduled or self._pending:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._idle.wait(timeout=remaining)
                else:
                    self._idle.wait()
            return True

    def shutdown(self, *, wait: bool = True) -> None:
        """Stop accepting new work and shut down the dedicated worker thread."""
        with self._lock:
            self._closed = True
            self._draining = wait
            if not wait:
                self._pending.clear()
            self._staged.clear()
            self._deferred_while_staging.clear()
            executor = self._executor
            self._executor = None
            if not wait:
                self._idle.notify_all()
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=not wait)
