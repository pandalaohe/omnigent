"""Overview and timeline projection for the task board, built on indexed ranges."""

from __future__ import annotations

import math
import threading
import time
import weakref
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Integer, cast, func, null, or_, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlProject,
    SqlTaskBoardAttention,
    SqlTaskBoardItem,
    SqlTaskBoardScopeCount,
    SqlTaskBoardSource,
    current_workspace_id,
)
from omnigent.server.task_board.models import (
    BOARD_MARK_VALUES,
    NATIVE_SOURCE,
    OPEN_PROGRESS,
    utc_text,
    utc_timestamp,
)
from omnigent.server.task_board.references import ItemRef, parse_ref
from omnigent.session_liveness import MOVING_LIVENESS, SessionLiveness
from omnigent.stores.task_board_snapshots import is_counter_visible, is_shadow, source_pin
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

if TYPE_CHECKING:
    from omnigent.stores.session_liveness_store import SessionLivenessStore
    from omnigent.stores.task_board_store import TaskBoardStore

HOUR_SECONDS = 3600.0
DAY_SECONDS = 24.0 * HOUR_SECONDS
FUTURE_WINDOW_SECONDS = 12.0 * HOUR_SECONDS
STALLED_THRESHOLD_SECONDS = 72.0 * HOUR_SECONDS
STALE_WAITING_SECONDS = 24.0 * HOUR_SECONDS


def active_board_marks(
    session: Session, scope_fn: Any, owner: str
) -> dict[tuple[str, str], tuple[str, float | None]]:
    """Return active reported-task board marks keyed by ``(source_id, uid)`` via mark index."""
    marks: dict[tuple[str, str], tuple[str, float | None]] = {}
    stmt = select(
        SqlTaskBoardAttention.ref,
        SqlTaskBoardAttention.board_mark,
        SqlTaskBoardAttention.board_mark_source_updated,
    ).where(
        *scope_fn(SqlTaskBoardAttention, owner),
        SqlTaskBoardAttention.board_mark.in_(BOARD_MARK_VALUES),
    )
    for ref, mark, source_updated in session.execute(stmt):
        parsed = parse_ref(str(ref))
        if (
            isinstance(parsed, ItemRef)
            and parsed.source_id != NATIVE_SOURCE
            and mark in BOARD_MARK_VALUES
        ):
            marks[(parsed.source_id, parsed.uid)] = (str(mark), source_updated)
    return marks


_INDEX_OVERLAP_SECONDS = 60.0
_INDEX_REBUILD_SECONDS = 3600.0
_BUCKET_ITEM_CAP = 40
_CLOSED_24H_ITEM_CAP = 200
_WAITING_ITEM_CAP = 200
_LIST_ITEM_CAP = 40
_LATER_ITEM_CAP = 40


def _parse_utc(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return utc_timestamp(value)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                return None
            ts = parsed.astimezone(UTC).timestamp()
            return ts if math.isfinite(ts) else None
        except (ValueError, OverflowError):
            return None


def _planned_bounds(body: Mapping[str, Any]) -> tuple[float | None, float | None]:
    """Return UTC timestamps for (start, due) parsed in the task's IANA timeZone."""
    tz_name = body.get("timeZone")
    tz: Any = UTC
    if isinstance(tz_name, str) and tz_name:
        try:
            tz = ZoneInfo(tz_name)
        except (ValueError, ZoneInfoNotFoundError):
            tz = UTC
    out: list[float | None] = []
    for field_name in ("start", "due"):
        raw = body.get(field_name)
        if not isinstance(raw, str) or not raw:
            out.append(None)
            continue
        try:
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=tz)
            ts = parsed.astimezone(UTC).timestamp()
            out.append(ts if math.isfinite(ts) else None)
        except (ValueError, OverflowError):
            out.append(None)
    return out[0], out[1]


def _activity_timestamp(body: Mapping[str, Any]) -> float | None:
    """Latest activity across source display, task update, progress change, and all work spans."""
    display = body.get("omnigent.ai:sourceDisplay")
    reported: list[float] = []
    if isinstance(display, Mapping):
        hist = display.get("historyState")
        if isinstance(hist, Mapping):
            for key in ("end", "last"):
                ts = _parse_utc(hist.get(key))
                if ts is not None:
                    reported.append(ts)
                    break
        last_act = _parse_utc(display.get("lastActivity"))
        if last_act is not None:
            reported.append(last_act)

    found: list[float] = list(reported)
    if not reported:
        for key in ("updated", "created"):
            ts = _parse_utc(body.get(key))
            if ts is not None:
                found.append(ts)
                break
    for key in ("progressUpdated", "omnigent.ai:closedSeen"):
        ts = _parse_utc(body.get(key))
        if ts is not None:
            found.append(ts)
    worked = body.get("omnigent.ai:workedBy")
    if isinstance(worked, list):
        for span in worked:
            if not isinstance(span, Mapping):
                continue
            for key in ("to", "from"):
                ts = _parse_utc(span.get(key))
                if ts is not None:
                    found.append(ts)
    return max(found) if found else None


def _started_timestamp(body: Mapping[str, Any]) -> float | None:
    """Earliest work span start, falling back to created."""
    starts: list[float] = []
    worked = body.get("omnigent.ai:workedBy")
    if isinstance(worked, list):
        for span in worked:
            if not isinstance(span, Mapping):
                continue
            ts = _parse_utc(span.get("from"))
            if ts is not None:
                starts.append(ts)
    if starts:
        return min(starts)
    return _parse_utc(body.get("created"))


def _recurrence_summary(body: Mapping[str, Any]) -> str | None:
    rules = body.get("recurrenceRules")
    if not isinstance(rules, list) or not rules:
        return None
    first = rules[0]
    if not isinstance(first, Mapping):
        return "recurring"
    freq = str(first.get("frequency") or "daily")
    interval = first.get("interval")
    if isinstance(interval, int) and interval > 1:
        return f"every {interval} {freq}"
    return freq


@dataclass(frozen=True)
class _OpenItemSummary:
    source_id: str
    uid: str
    project_key: str
    group_id: str
    key: str | None
    title: str
    progress: str
    shelved: bool
    waiting_on: str | None
    waiting_note: str | None
    waiting_since_ts: float | None
    has_non_native_live_span: bool
    non_native_live_sessions: tuple[str, ...]
    unended_native_spans: tuple[tuple[str, float | None], ...]
    worked_session_ids: tuple[str, ...]
    linked_session_ids: tuple[str, ...]
    last_activity_ts: float | None
    started_ts: float | None
    updated_ts: float | None
    sequence: int
    changed_at: float
    start_ts: float | None
    due_ts: float | None
    recur_summary: str | None
    has_continue_after: bool

    def future_planned_at(self, now: float) -> float | None:
        candidates = [ts for ts in (self.start_ts, self.due_ts) if ts is not None and ts > now]
        return min(candidates) if candidates else None

    def has_any_planned(self) -> bool:
        return self.start_ts is not None or self.due_ts is not None

    def active_waiting_at(self, now: float) -> float | None:
        if self.waiting_on != "user":
            return None
        since = self.waiting_since_ts if self.waiting_since_ts is not None else self.updated_ts
        return since if since is not None and now - since <= STALE_WAITING_SECONDS else None


def _summarize_open_row(row: SqlTaskBoardItem) -> _OpenItemSummary:
    body = row.body or {}
    keywords = body.get("keywords")
    shelved = isinstance(keywords, Mapping) and bool(keywords.get("shelved"))

    waiting = body.get("omnigent.ai:waiting")
    waiting_on = (
        str(waiting.get("on"))
        if isinstance(waiting, Mapping) and isinstance(waiting.get("on"), str)
        else None
    )
    waiting_note = (
        str(waiting.get("note"))
        if isinstance(waiting, Mapping) and isinstance(waiting.get("note"), str)
        else None
    )
    waiting_since_ts = _parse_utc(waiting.get("since")) if isinstance(waiting, Mapping) else None

    non_native_live: list[str] = []
    unended_native: list[tuple[str, float | None]] = []
    worked_sessions: list[str] = []
    has_non_native_live = False
    is_native = row.source_id == NATIVE_SOURCE
    worked = body.get("omnigent.ai:workedBy")
    if isinstance(worked, list):
        for span in worked:
            if not isinstance(span, Mapping):
                continue
            sid = span.get("session")
            if isinstance(sid, str) and sid:
                sid_clean = sid.removeprefix("session:")
                if sid_clean not in worked_sessions:
                    worked_sessions.append(sid_clean)
                if not span.get("to"):
                    if is_native:
                        unended_native.append((sid_clean, _parse_utc(span.get("from"))))
                    else:
                        has_non_native_live = True
                        if sid_clean not in non_native_live:
                            non_native_live.append(sid_clean)
            elif not span.get("to"):
                has_non_native_live = True

    linked_sessions = set(worked_sessions)
    task_owner = body.get("omnigent.ai:owner")
    if isinstance(task_owner, str) and task_owner.startswith("session:"):
        linked_sessions.add(task_owner.removeprefix("session:"))
    display = body.get("omnigent.ai:sourceDisplay")
    if isinstance(display, Mapping):
        sessions = display.get("sessions")
        if isinstance(sessions, list):
            for sess in sessions:
                if not isinstance(sess, Mapping):
                    continue
                sid = sess.get("id")
                if isinstance(sid, str) and sid:
                    linked_sessions.add(sid)
                if sess.get("status") == "running":
                    has_non_native_live = True
                    if isinstance(sid, str) and sid and sid not in non_native_live:
                        non_native_live.append(sid)

    start_ts, due_ts = _planned_bounds(body)
    key_raw = body.get("omnigent.ai:key")
    key = key_raw if isinstance(key_raw, str) and key_raw else (row.key_text or None)
    title_raw = body.get("title")
    title = title_raw if isinstance(title_raw, str) and title_raw else row.uid
    group_id = row.group_id or ""
    updated_ts = _parse_utc(body.get("updated"))
    last_activity_ts = _activity_timestamp(body)
    started_ts = _started_timestamp(body)

    return _OpenItemSummary(
        source_id=row.source_id,
        uid=row.uid,
        project_key=row.project_key or "",
        group_id=group_id,
        key=key,
        title=title,
        progress=row.progress,
        shelved=shelved,
        waiting_on=waiting_on,
        waiting_note=waiting_note,
        waiting_since_ts=waiting_since_ts,
        has_non_native_live_span=has_non_native_live,
        non_native_live_sessions=tuple(non_native_live),
        unended_native_spans=tuple(unended_native),
        worked_session_ids=tuple(worked_sessions),
        linked_session_ids=tuple(sorted(linked_sessions)),
        last_activity_ts=last_activity_ts,
        started_ts=started_ts,
        updated_ts=updated_ts,
        sequence=row.sequence,
        changed_at=float(row.changed_at),
        start_ts=start_ts,
        due_ts=due_ts,
        recur_summary=_recurrence_summary(body),
        has_continue_after=bool(body.get("omnigent.ai:continueAfter")),
    )


def _index_by_project(
    items: Mapping[tuple[str, str], _OpenItemSummary],
) -> tuple[dict[str, dict[tuple[str, str], _OpenItemSummary]], dict[tuple[str, str], int]]:
    by_project: dict[str, dict[tuple[str, str], _OpenItemSummary]] = {}
    scope_counts: dict[tuple[str, str], int] = {}
    for item_key, summary in items.items():
        by_project.setdefault(summary.project_key, {})[item_key] = summary
        sc_key = (summary.project_key, summary.group_id)
        scope_counts[sc_key] = scope_counts.get(sc_key, 0) + 1
    return by_project, scope_counts


@dataclass(frozen=True)
class _OwnerOverviewState:
    rebuilt_at: float
    watermark: float = 0.0
    source_meta: dict[str, tuple[str | None, str | None, str | None, str | None]] = field(
        default_factory=dict
    )
    items: dict[tuple[str, str], _OpenItemSummary] = field(default_factory=dict)
    items_by_project: dict[str, dict[tuple[str, str], _OpenItemSummary]] = field(
        default_factory=dict
    )
    scope_counts: dict[tuple[str, str], int] = field(default_factory=dict)


def _source_last_write_time(source: SqlTaskBoardSource) -> str | None:
    last_write = source.last_write
    if isinstance(last_write, Mapping):
        raw = last_write.get("time")
        if isinstance(raw, str) and raw:
            return raw
    return None


def _group_display_name(body: Mapping[str, Any]) -> str | None:
    group = body.get("omnigent.ai:group")
    if isinstance(group, Mapping):
        raw = group.get("name")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


class OverviewOpenIndex:
    """Per-workspace-and-owner incremental index of open visible task summaries.

    Serialization happens per ``(workspace_id, owner)`` before the DB snapshot opens so
    requests for different owners never block each other and snapshots stay consistent.
    """

    def __init__(
        self,
        *,
        overlap_seconds: float = _INDEX_OVERLAP_SECONDS,
        rebuild_seconds: float = _INDEX_REBUILD_SECONDS,
    ) -> None:
        self._overlap = overlap_seconds
        self._rebuild = rebuild_seconds
        self._guard = threading.Lock()
        self._owner_locks: dict[tuple[int, str], threading.Lock] = {}
        self._owners: dict[tuple[int, str], _OwnerOverviewState] = {}

    def owner_lock(self, owner: str) -> threading.Lock:
        key = (current_workspace_id(), owner)
        with self._guard:
            lock = self._owner_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._owner_locks[key] = lock
            return lock

    def invalidate_owner(self, owner: str) -> None:
        key = (current_workspace_id(), owner)
        with self.owner_lock(owner):
            self._owners.pop(key, None)

    def commit(self, owner: str, state: _OwnerOverviewState | None) -> None:
        """Publish a prepared index state after the DB read transaction succeeds."""
        if state is None:
            return
        self._owners[(current_workspace_id(), owner)] = state

    def sync(
        self,
        session: Session,
        scope_fn: Any,
        owner: str,
        visible_sources: dict[str, SqlTaskBoardSource],
        wall_now: float,
        *,
        project: str | None = None,
        group: str | None = None,
    ) -> tuple[list[_OpenItemSummary], _OwnerOverviewState | None]:
        """Synchronize and return (open_items, pending_state); publish via ``commit``."""
        key = (current_workspace_id(), owner)
        source_meta = {
            src_id: (
                src.project_id,
                src.source_generation,
                (source_pin(src) or {}).get("id"),
                _source_last_write_time(src),
            )
            for src_id, src in visible_sources.items()
        }
        visible_ids = sorted(visible_sources)
        state = self._owners.get(key)
        full = state is None or wall_now - state.rebuilt_at >= self._rebuild

        if not visible_ids:
            empty_state = _OwnerOverviewState(
                rebuilt_at=wall_now,
                watermark=max(0.0, wall_now - self._overlap),
            )
            return [], empty_state

        # A selected series uses the project/group/closed index even when the
        # owner-wide cache is warm. Synchronizing that cache would walk unrelated work.
        if project is not None and (group is not None or full):
            stmt = select(SqlTaskBoardItem).where(
                *scope_fn(SqlTaskBoardItem, owner),
                SqlTaskBoardItem.project_key == project,
                SqlTaskBoardItem.closed_key.is_(None),
                SqlTaskBoardItem.gone_at.is_(None),
                SqlTaskBoardItem.source_id.in_(visible_ids),
            )
            if group is not None:
                stmt = stmt.where(SqlTaskBoardItem.group_id == group)
            return (
                [
                    _summarize_open_row(row)
                    for row in session.scalars(stmt)
                    if row.progress in OPEN_PROGRESS
                ],
                None,
            )

        if full or state is None:
            rows = list(
                session.scalars(
                    select(SqlTaskBoardItem).where(
                        *scope_fn(SqlTaskBoardItem, owner),
                        SqlTaskBoardItem.closed_key.is_(None),
                        SqlTaskBoardItem.gone_at.is_(None),
                        SqlTaskBoardItem.source_id.in_(visible_ids),
                    )
                )
            )
            items = {
                (row.source_id, row.uid): _summarize_open_row(row)
                for row in rows
                if row.progress in OPEN_PROGRESS
            }
            by_project, scope_counts = _index_by_project(items)
            pending_state = _OwnerOverviewState(
                rebuilt_at=wall_now,
                watermark=max(0.0, wall_now - self._overlap),
                source_meta=source_meta,
                items=items,
                items_by_project=by_project,
                scope_counts=scope_counts,
            )
            return list(items.values()), pending_state

        # Incremental warm sync into a fresh copy (publish only after all reads succeed).
        removed_sources = set(state.source_meta) - set(source_meta)
        reload_sources: list[str] = []
        reassigned_projects: dict[str, str] = {}
        delta_watermark = state.watermark
        for src_id, meta in source_meta.items():
            prev = state.source_meta.get(src_id)
            if prev is None:
                reload_sources.append(src_id)
            elif prev[1] != meta[1] or prev[2] != meta[2]:
                removed_sources.add(src_id)
                reload_sources.append(src_id)
            else:
                if prev[0] != meta[0]:
                    proj_key = (
                        meta[0]
                        if meta[0]
                        else ("" if src_id == NATIVE_SOURCE else f"src:{src_id}")
                    )
                    reassigned_projects[src_id] = proj_key
                if prev[3] != meta[3] and meta[3] is not None:
                    write_ts = _parse_utc(meta[3])
                    if write_ts is not None and write_ts < delta_watermark:
                        delta_watermark = max(0.0, write_ts - 1.0)

        next_items = {k: v for k, v in state.items.items() if k[0] not in removed_sources}
        if reassigned_projects:
            next_items = {
                k: (
                    replace(v, project_key=reassigned_projects[k[0]])
                    if k[0] in reassigned_projects
                    else v
                )
                for k, v in next_items.items()
            }

        # Incremental delta on ix_task_board_items_changed.
        delta_rows = list(
            session.scalars(
                select(SqlTaskBoardItem).where(
                    *scope_fn(SqlTaskBoardItem, owner),
                    SqlTaskBoardItem.changed_at >= delta_watermark,
                    SqlTaskBoardItem.source_id.in_(visible_ids),
                )
            )
        )
        for row in delta_rows:
            item_key = (row.source_id, row.uid)
            if row.gone_at is None and row.progress in OPEN_PROGRESS:
                next_items[item_key] = _summarize_open_row(row)
            else:
                next_items.pop(item_key, None)

        if reload_sources:
            reloaded = list(
                session.scalars(
                    select(SqlTaskBoardItem).where(
                        *scope_fn(SqlTaskBoardItem, owner),
                        SqlTaskBoardItem.closed_key.is_(None),
                        SqlTaskBoardItem.gone_at.is_(None),
                        SqlTaskBoardItem.source_id.in_(sorted(reload_sources)),
                    )
                )
            )
            for row in reloaded:
                if row.progress in OPEN_PROGRESS:
                    next_items[(row.source_id, row.uid)] = _summarize_open_row(row)

        # Verify against task_board_scope_counts (PK-indexed) to catch backdated mutations
        # whose changed_at fell behind delta_watermark.
        live_scope_counts: dict[tuple[str, str], int] = {}
        for pk, gid, open_n in session.execute(
            select(
                SqlTaskBoardScopeCount.project_key,
                SqlTaskBoardScopeCount.group_id,
                SqlTaskBoardScopeCount.open_n,
            ).where(*scope_fn(SqlTaskBoardScopeCount, owner))
        ):
            count = int(open_n)
            if count > 0:
                live_scope_counts[(str(pk), str(gid))] = count

        by_project, candidate_counts = _index_by_project(next_items)
        if candidate_counts != live_scope_counts:
            mismatched = sorted(set(candidate_counts) | set(live_scope_counts))
            dirty_scopes = [
                sc for sc in mismatched if candidate_counts.get(sc, 0) != live_scope_counts.get(sc)
            ]
            dirty_set = set(dirty_scopes)
            next_items = {
                k: v for k, v in next_items.items() if (v.project_key, v.group_id) not in dirty_set
            }
            for pk, gid in dirty_scopes:
                if live_scope_counts.get((pk, gid), 0) <= 0:
                    continue
                scope_rows = list(
                    session.scalars(
                        select(SqlTaskBoardItem).where(
                            *scope_fn(SqlTaskBoardItem, owner),
                            SqlTaskBoardItem.project_key == pk,
                            SqlTaskBoardItem.group_id == gid,
                            SqlTaskBoardItem.closed_key.is_(None),
                            SqlTaskBoardItem.gone_at.is_(None),
                            SqlTaskBoardItem.source_id.in_(visible_ids),
                        )
                    )
                )
                for row in scope_rows:
                    if row.progress in OPEN_PROGRESS:
                        next_items[(row.source_id, row.uid)] = _summarize_open_row(row)
            by_project, candidate_counts = _index_by_project(next_items)

        pending_state = _OwnerOverviewState(
            rebuilt_at=state.rebuilt_at,
            watermark=max(0.0, wall_now - self._overlap),
            source_meta=source_meta,
            items=next_items,
            items_by_project=by_project,
            scope_counts=candidate_counts,
        )
        if project is not None:
            return list(by_project.get(project, {}).values()), pending_state
        return list(next_items.values()), pending_state


# custom-lint: disable-next=workspace-scoped-cache -- inner dicts key by (workspace_id, owner)
_STORE_INDEXES: weakref.WeakKeyDictionary[Any, OverviewOpenIndex] = weakref.WeakKeyDictionary()
_STORE_INDEXES_LOCK = threading.Lock()


def overview_index_for_store(store: TaskBoardStore) -> OverviewOpenIndex:
    with _STORE_INDEXES_LOCK:
        index = _STORE_INDEXES.get(store)
        if index is None:
            index = OverviewOpenIndex()
            _STORE_INDEXES[store] = index
        return index


def read_task_board_overview(
    store: TaskBoardStore,
    owner: str,
    *,
    project: str | None = None,
    group: str | None = None,
    project_owner: str | None = None,
    include_unowned_projects: bool = False,
    now: float | None = None,
    now_limit: int = 50,
    open_index: OverviewOpenIndex | None = None,
    liveness_store: SessionLivenessStore | None = None,
    online_hosts: Collection[str] = (),
) -> dict[str, Any]:
    """Read overview counts, waiting lists, timeline buckets, and project progress."""
    index = open_index if open_index is not None else overview_index_for_store(store)
    with index.owner_lock(owner):
        pending_holder: list[_OwnerOverviewState | None] = []

        def _run(session: Session) -> dict[str, Any]:
            payload, pending_state = _build_overview_with_state(
                session,
                store._scope,
                index,
                owner,
                project=project,
                group=group,
                project_owner=project_owner,
                include_unowned_projects=include_unowned_projects,
                session_lookup=store.session_lookup,
                liveness_store=liveness_store,
                online_hosts=online_hosts,
                now=now,
                now_limit=now_limit,
            )
            pending_holder.append(pending_state)
            return payload

        result = store._read("read_task_overview", _run)
        if pending_holder:
            index.commit(owner, pending_holder[0])
        return result


def _normalize_session_id(session_id: str) -> str | None:
    with suppress(InvalidUuidError):
        return uuid_to_bytes(session_id).hex()
    return None


def _resolve_live_activity(
    item: _OpenItemSummary,
    archived_sessions: Mapping[str, int | None],
) -> tuple[bool, tuple[str, ...], float | None]:
    has_live = item.has_non_native_live_span
    live_ids = list(item.non_native_live_sessions)
    activity_ts = item.last_activity_ts
    for sid, from_ts in item.unended_native_spans:
        norm = _normalize_session_id(sid)
        archived_at = archived_sessions.get(sid)
        if archived_at is None and norm is not None:
            archived_at = archived_sessions.get(norm)
        if archived_at is not None:
            end_ts = (
                max(from_ts, float(archived_at)) if from_ts is not None else float(archived_at)
            )
            activity_ts = max(activity_ts, end_ts) if activity_ts is not None else end_ts
        else:
            has_live = True
            if sid not in live_ids:
                live_ids.append(sid)
    return has_live, tuple(live_ids), activity_ts


def _item_payload(
    item: _OpenItemSummary,
    *,
    state: str,
    live_sessions: tuple[str, ...],
    now: float,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    future_at = item.future_planned_at(now)
    payload: dict[str, Any] = {
        "source": item.source_id,
        "uid": item.uid,
        "projectKey": item.project_key,
        "groupId": item.group_id,
        "key": item.key,
        "title": item.title,
        "progress": item.progress,
        "state": state,
        "scheduled": future_at is not None,
        "plannedAt": utc_text(future_at) if future_at is not None else None,
        "liveSessions": list(live_sessions),
        "workedSessions": list(item.worked_session_ids),
    }
    if item.waiting_note:
        payload["waitingNote"] = item.waiting_note
        payload["waitingSince"] = (
            utc_text(item.waiting_since_ts) if item.waiting_since_ts is not None else None
        )
    if extra:
        payload.update(extra)
    return payload


def _closed_item_payload(row: SqlTaskBoardItem, closed_ts: float) -> dict[str, Any]:
    body = row.body or {}
    key_raw = body.get("omnigent.ai:key")
    key = key_raw if isinstance(key_raw, str) and key_raw else (row.key_text or None)
    title_raw = body.get("title")
    title = title_raw if isinstance(title_raw, str) and title_raw else row.uid
    return {
        "source": row.source_id,
        "uid": row.uid,
        "projectKey": row.project_key or "",
        "groupId": row.group_id or "",
        "key": key,
        "title": title,
        "progress": row.progress,
        "closedAt": utc_text(closed_ts),
    }


def _linked_liveness(
    store: SessionLivenessStore | None,
    owner: str,
    items: Iterable[_OpenItemSummary],
    online_hosts: Collection[str],
    now: float,
) -> dict[str, SessionLiveness] | None:
    if store is None:
        return None
    ids = {
        norm
        for item in items
        for sid in item.linked_session_ids
        if (norm := _normalize_session_id(sid)) is not None
    }
    return store.get_many(owner, ids, online_hosts, now=now)


def _classify(
    item: _OpenItemSummary,
    *,
    has_live_span: bool,
    activity_ts: float | None,
    now: float,
    linked_liveness: Mapping[str, SessionLiveness] | None = None,
) -> str:
    if item.shelved:
        return "shelved"
    if item.active_waiting_at(now) is not None:
        return "waiting"
    if linked_liveness is not None:
        states = {
            linked_liveness.get(_normalize_session_id(sid) or "")
            for sid in item.linked_session_ids
        }
        if "inbox" in states:
            return "waiting"
        if MOVING_LIVENESS.intersection(states):
            return "running"
        if states.intersection(("stopped", "failed")):
            return "stopped"
        if item.future_planned_at(now) is not None:
            return "scheduled"
    elif has_live_span:
        return "running"
    if item.progress == "in-process":
        if activity_ts is not None and (now - activity_ts) > STALLED_THRESHOLD_SECONDS:
            return "stalled"
        return "doing"
    return "todo"


def _is_now(item: _OpenItemSummary, state: str, activity_ts: float | None, now: float) -> bool:
    if item.shelved:
        return False
    if state in {"waiting", "running"}:
        return True
    future_at = item.future_planned_at(now)
    if future_at is not None and future_at <= now + FUTURE_WINDOW_SECONDS:
        return True
    recent_candidates = [
        ts for ts in (item.updated_ts, activity_ts, item.changed_at) if ts is not None
    ]
    recent_ts = max(recent_candidates) if recent_candidates else item.changed_at
    return (now - recent_ts) <= DAY_SECONDS


def _resolve_project_names(
    session: Session,
    project_ids: list[str],
    *,
    project_owner: str | None,
    include_unowned_projects: bool,
) -> dict[str, str]:
    """Fetch names only for returned UUID project keys, enforcing workspace and owner scope."""
    valid_ids: list[str] = []
    for raw in project_ids:
        norm = _normalize_session_id(raw)
        if norm is not None:
            valid_ids.append(norm)
    if not valid_ids:
        return {}
    ws = current_workspace_id()
    if include_unowned_projects:
        owner_filter: Any = (
            or_(SqlProject.user_id == project_owner, SqlProject.user_id.is_(None))
            if project_owner is not None
            else SqlProject.user_id.is_(None)
        )
    elif project_owner is not None:
        owner_filter = SqlProject.user_id == project_owner
    else:
        owner_filter = SqlProject.user_id.is_(None)

    names: dict[str, str] = {}
    for offset in range(0, len(valid_ids), 250):
        chunk = valid_ids[offset : offset + 250]
        for proj_id, proj_name in session.execute(
            select(SqlProject.id, SqlProject.name).where(
                SqlProject.workspace_id == ws,
                SqlProject.id.in_(chunk),
                owner_filter,
            )
        ):
            if proj_id and proj_name:
                names[str(proj_id)] = str(proj_name)
    return names


def build_overview(
    session: Session,
    scope_fn: Any,
    open_index: OverviewOpenIndex,
    owner: str,
    *,
    project: str | None = None,
    project_owner: str | None = None,
    include_unowned_projects: bool = False,
    session_lookup: Callable[[Session, str, set[str]], dict[str, int | None]] | None = None,
    now: float | None = None,
    now_limit: int = 50,
) -> dict[str, Any]:
    """Assemble the overview and timeline projection using indexed reads only."""
    payload, pending_state = _build_overview_with_state(
        session,
        scope_fn,
        open_index,
        owner,
        project=project,
        project_owner=project_owner,
        include_unowned_projects=include_unowned_projects,
        session_lookup=session_lookup,
        now=now,
        now_limit=now_limit,
    )
    open_index.commit(owner, pending_state)
    return payload


def _build_overview_with_state(
    session: Session,
    scope_fn: Any,
    open_index: OverviewOpenIndex,
    owner: str,
    *,
    project: str | None = None,
    group: str | None = None,
    project_owner: str | None = None,
    include_unowned_projects: bool = False,
    session_lookup: Callable[[Session, str, set[str]], dict[str, int | None]] | None = None,
    liveness_store: SessionLivenessStore | None = None,
    online_hosts: Collection[str] = (),
    now: float | None = None,
    now_limit: int = 50,
) -> tuple[dict[str, Any], _OwnerOverviewState | None]:
    """Assemble overview projection and return prepared cache state for post-tx publish."""
    as_of = float(now) if now is not None else time.time()
    wall_now = time.time()
    past_from = as_of - DAY_SECONDS
    future_to = as_of + FUTURE_WINDOW_SECONDS

    source_rows = list(
        session.scalars(
            select(SqlTaskBoardSource).where(
                *scope_fn(SqlTaskBoardSource, owner),
                SqlTaskBoardSource.source_id != "",
            )
        )
    )
    visible_sources = {
        row.source_id: row for row in source_rows if not is_shadow(row) and is_counter_visible(row)
    }
    visible_ids = sorted(visible_sources)

    open_items, pending_state = open_index.sync(
        session, scope_fn, owner, visible_sources, wall_now, project=project, group=group
    )

    # Indexed planned_key read for the next-12h window (ix_task_board_items_planned_key).
    planned_window_items: dict[tuple[str, str], _OpenItemSummary] = {}
    if visible_ids:
        planned_stmt = (
            select(SqlTaskBoardItem)
            .where(
                *scope_fn(SqlTaskBoardItem, owner),
                SqlTaskBoardItem.planned_key.is_not(None),
                SqlTaskBoardItem.planned_key > as_of,
                SqlTaskBoardItem.planned_key <= future_to,
                SqlTaskBoardItem.closed_key.is_(None),
                SqlTaskBoardItem.gone_at.is_(None),
                SqlTaskBoardItem.source_id.in_(visible_ids),
            )
            .order_by(SqlTaskBoardItem.planned_key.asc())
            .limit(_LIST_ITEM_CAP * 2)
        )
        if project is not None:
            planned_stmt = planned_stmt.where(SqlTaskBoardItem.project_key == project)
        if group is not None:
            planned_stmt = planned_stmt.where(SqlTaskBoardItem.group_id == group)
        for row in session.scalars(planned_stmt):
            if row.progress in OPEN_PROGRESS:
                planned_window_items[(row.source_id, row.uid)] = _summarize_open_row(row)

    linked_liveness = _linked_liveness(
        liveness_store, owner, (*open_items, *planned_window_items.values()), online_hosts, as_of
    )
    # Batched archived-session lookup for unended native workedBy spans (matches store item read).
    archived_sessions: dict[str, int | None] = {}
    if session_lookup is not None:
        native_session_ids: set[str] = set()
        for item in open_items:
            for sid, _ in item.unended_native_spans:
                norm = _normalize_session_id(sid)
                if norm is not None:
                    native_session_ids.add(norm)
        for item in planned_window_items.values():
            for sid, _ in item.unended_native_spans:
                norm = _normalize_session_id(sid)
                if norm is not None:
                    native_session_ids.add(norm)
        if native_session_ids:
            archived_sessions = session_lookup(session, owner, native_session_ids)

    active_marks = (
        active_board_marks(session, scope_fn, owner)
        if (
            any(item.source_id != NATIVE_SOURCE for item in open_items)
            or any(item.source_id != NATIVE_SOURCE for item in planned_window_items.values())
        )
        else {}
    )

    # Read past-24h closed detail items via ix_task_board_items_closed_key / project_closed.
    closed_items: list[tuple[SqlTaskBoardItem, float]] = []
    closed_scopes: dict[tuple[str, str], str | None] = {}
    closed_truncated = False
    if visible_ids:
        closed_stmt = select(SqlTaskBoardItem).where(
            *scope_fn(SqlTaskBoardItem, owner),
            SqlTaskBoardItem.closed_key.is_not(None),
            SqlTaskBoardItem.closed_key >= past_from,
            SqlTaskBoardItem.closed_key <= as_of,
            SqlTaskBoardItem.gone_at.is_(None),
            SqlTaskBoardItem.source_id.in_(visible_ids),
        )
        if project is not None:
            closed_stmt = closed_stmt.where(SqlTaskBoardItem.project_key == project)
        if group is not None:
            closed_stmt = closed_stmt.where(SqlTaskBoardItem.group_id == group)
        fetched_closed = list(
            session.scalars(
                closed_stmt.order_by(
                    SqlTaskBoardItem.closed_key.desc(),
                    SqlTaskBoardItem.uid.desc(),
                    SqlTaskBoardItem.source_id.desc(),
                ).limit(_CLOSED_24H_ITEM_CAP + 1)
            )
        )
        if len(fetched_closed) > _CLOSED_24H_ITEM_CAP:
            closed_truncated = True
            fetched_closed = fetched_closed[:_CLOSED_24H_ITEM_CAP]
        for row in fetched_closed:
            if row.progress in OPEN_PROGRESS or row.closed_key is None:
                continue
            closed_items.append((row, float(row.closed_key)))
            scope = (row.project_key or "", row.group_id or "")
            if closed_scopes.get(scope) is None:
                closed_scopes[scope] = _group_display_name(row.body or {})

    # Project stats aggregation.
    proj_stats: dict[str, dict[str, int]] = {}

    def _proj(key: str) -> dict[str, int]:
        bucket = proj_stats.get(key)
        if bucket is None:
            bucket = {
                "now": 0,
                "wait": 0,
                "run": 0,
                "rest": 0,
                "open": 0,
                "shelved": 0,
                "done24": 0,
                "stalled": 0,
            }
            proj_stats[key] = bucket
        return bucket

    exact_done2h_counts: list[int] | None = None
    if closed_truncated and visible_ids:
        # Both summaries share the same indexed 24h range. Keep bucket counts
        # and distinct series separate so their result sizes do not multiply.
        recent = select(
            SqlTaskBoardItem.project_key, SqlTaskBoardItem.group_id, SqlTaskBoardItem.closed_key
        ).where(
            *scope_fn(SqlTaskBoardItem, owner),
            SqlTaskBoardItem.closed_key >= past_from,
            SqlTaskBoardItem.closed_key <= as_of,
            SqlTaskBoardItem.gone_at.is_(None),
            SqlTaskBoardItem.source_id.in_(visible_ids),
            SqlTaskBoardItem.progress.notin_(tuple(OPEN_PROGRESS)),
        )
        if project is not None:
            recent = recent.where(SqlTaskBoardItem.project_key == project)
        if group is not None:
            recent = recent.where(SqlTaskBoardItem.group_id == group)
        closures = recent.cte("recent_closures")
        bucket_expr = cast(func.floor((closures.c.closed_key - past_from) / 7200.0), Integer)
        bucket_counts = select(closures.c.project_key, null(), bucket_expr, func.count()).group_by(
            closures.c.project_key, bucket_expr
        )
        # DISTINCT resolves an untyped NULL to text on PostgreSQL; type it to match the counts.
        no_count = cast(null(), Integer)
        series = select(closures.c.project_key, closures.c.group_id, no_count, no_count).distinct()
        exact_by_project: dict[str, int] = {}
        exact_done2h_counts = [0] * 12
        for raw_pk, raw_group, raw_idx, raw_cnt in session.execute(
            bucket_counts.union_all(series)
        ):
            pk = str(raw_pk or "")
            if raw_cnt is None:
                closed_scopes.setdefault((pk, str(raw_group or "")), None)
                continue
            cnt = int(raw_cnt)
            exact_by_project[pk] = exact_by_project.get(pk, 0) + cnt
            if raw_idx is not None:
                idx2 = max(0, min(11, int(raw_idx)))
                exact_done2h_counts[idx2] += cnt

        done24_total = sum(exact_by_project.values())
        for pk, count in exact_by_project.items():
            _proj(pk)["done24"] = count
        done24_projects = sum(1 for c in exact_by_project.values() if c > 0)
    else:
        done24_total = len(closed_items)
        done24_proj_set: set[str] = set()
        for row, _ in closed_items:
            pk = row.project_key or ""
            _proj(pk)["done24"] += 1
            done24_proj_set.add(pk)
        done24_projects = len(done24_proj_set)

    # Classify open items into lightweight candidates; materialize payloads after slicing.
    waiting_decide: list[tuple[float, _OpenItemSummary, tuple[str, ...], str]] = []
    waiting_stalled: list[tuple[float, _OpenItemSummary, str, tuple[str, ...], bool]] = []
    now_entries: list[tuple[int, float, _OpenItemSummary, str, tuple[str, ...]]] = []
    started_recent: list[tuple[float, _OpenItemSummary, str, tuple[str, ...]]] = []
    earlier_in_process: list[tuple[float, _OpenItemSummary, str, tuple[str, ...]]] = []
    future_12h_map: dict[
        tuple[str, str], tuple[float, _OpenItemSummary, str, tuple[str, ...]]
    ] = {}
    later_items: list[
        tuple[int, float, _OpenItemSummary, str, tuple[str, ...], dict[str, Any]]
    ] = []
    unplanned_todo: list[tuple[float, _OpenItemSummary, str, tuple[str, ...]]] = []

    shelved_count = 0
    now_count = 0
    other_open_count = 0
    stalled_count = 0
    waiting_tasks_count = 0
    running_tasks_count = 0

    sources_with_open: set[str] = set()
    sources_with_planned: set[str] = set()
    state_rank = {"waiting": 0, "running": 1, "doing": 2, "todo": 3, "stalled": 4}

    for item in open_items:
        mark = (
            active_marks.get((item.source_id, item.uid))
            if item.source_id != NATIVE_SOURCE
            else None
        )
        mark_active = mark is not None and (mark[1] is None or item.changed_at <= mark[1] + 1e-6)
        if mark_active and mark is not None and mark[0] == "closed":
            continue
        if item.source_id != NATIVE_SOURCE:
            sources_with_open.add(item.source_id)
            if item.has_any_planned():
                sources_with_planned.add(item.source_id)

        has_live, live_ids, activity_ts = _resolve_live_activity(item, archived_sessions)
        state = (
            "shelved"
            if mark_active and mark is not None and mark[0] == "shelved"
            else _classify(
                item,
                has_live_span=has_live,
                activity_ts=activity_ts,
                now=as_of,
                linked_liveness=linked_liveness,
            )
        )
        proj_bucket = _proj(item.project_key)

        if state == "shelved":
            shelved_count += 1
            proj_bucket["shelved"] += 1
            continue

        proj_bucket["open"] += 1
        in_now = _is_now(item, state, activity_ts, as_of)
        if in_now:
            now_count += 1
            proj_bucket["now"] += 1
        else:
            other_open_count += 1
            proj_bucket["rest"] += 1

        if state == "waiting":
            waiting_tasks_count += 1
            proj_bucket["wait"] += 1
            note_at = item.active_waiting_at(as_of)
            wait_at = note_at if note_at is not None else item.updated_ts or item.changed_at
            note = item.waiting_note if note_at is not None else None
            waiting_decide.append((wait_at, item, live_ids, note or item.title))
        elif state == "running":
            running_tasks_count += 1
            proj_bucket["run"] += 1
        elif state == "stalled":
            stalled_count += 1
            proj_bucket["stalled"] += 1
            act_at = activity_ts or item.updated_ts or item.changed_at
            waiting_stalled.append((act_at, item, state, live_ids, in_now))

        if in_now:
            sort_ts = activity_ts or item.updated_ts or item.changed_at
            now_entries.append((state_rank.get(state, 5), -sort_ts, item, state, live_ids))

        # Timeline: past 24h starts vs earlier in-process.
        if item.progress == "in-process":
            if item.started_ts is not None and past_from <= item.started_ts <= as_of:
                started_recent.append((item.started_ts, item, state, live_ids))
            else:
                ref_ts = item.started_ts or item.updated_ts or item.changed_at
                if ref_ts < past_from:
                    earlier_in_process.append((ref_ts, item, state, live_ids))

        # Timeline: future 12h vs later / recurring / deferred vs unplanned todo.
        future_at = item.future_planned_at(as_of)
        if future_at is not None:
            if future_at <= future_to:
                future_12h_map[(item.source_id, item.uid)] = (future_at, item, state, live_ids)
            else:
                later_items.append((0, future_at, item, state, live_ids, {"laterKind": "planned"}))
        elif item.recur_summary:
            later_items.append(
                (
                    1,
                    item.changed_at,
                    item,
                    state,
                    live_ids,
                    {"laterKind": "recurring", "recurText": item.recur_summary},
                )
            )
        elif item.has_continue_after:
            later_items.append(
                (2, item.changed_at, item, state, live_ids, {"laterKind": "deferred"})
            )
        elif state == "todo":
            unplanned_todo.append((item.updated_ts or item.changed_at, item, state, live_ids))

    # Merge indexed planned_key window rows (deduplicated; guarantees index-backed future nodes).
    for item_key, item in planned_window_items.items():
        if item_key in future_12h_map:
            continue
        mark = active_marks.get(item_key) if item.source_id != NATIVE_SOURCE else None
        if mark is not None and (mark[1] is None or item.changed_at <= mark[1] + 1e-6):
            continue
        has_live, live_ids, activity_ts = _resolve_live_activity(item, archived_sessions)
        state = _classify(
            item,
            has_live_span=has_live,
            activity_ts=activity_ts,
            now=as_of,
            linked_liveness=linked_liveness,
        )
        if state == "shelved":
            continue
        future_at = item.future_planned_at(as_of)
        if future_at is not None and future_at <= future_to:
            future_12h_map[item_key] = (future_at, item, state, live_ids)

    waiting_decide.sort(key=lambda entry: entry[0])
    waiting_stalled.sort(key=lambda entry: entry[0])
    now_entries.sort(key=lambda entry: (entry[0], entry[1]))
    future_12h = sorted(future_12h_map.values(), key=lambda entry: entry[0])
    later_items.sort(key=lambda entry: (entry[0], entry[1]))
    earlier_in_process.sort(key=lambda entry: entry[0])
    unplanned_todo.sort(key=lambda entry: -entry[0])

    # Build timeline past 24h buckets: done 6h (4) & 2h (12), started 6h (4) & 3h (8).
    def _make_buckets(count: int, width_hours: int) -> list[dict[str, Any]]:
        width_s = width_hours * HOUR_SECONDS
        return [
            {
                "index": idx,
                "from": utc_text(past_from + idx * width_s),
                "to": utc_text(past_from + (idx + 1) * width_s),
                "count": 0,
                "items": [],
            }
            for idx in range(count)
        ]

    done_6h = _make_buckets(4, 6)
    done_2h = _make_buckets(12, 2)
    for row, closed_ts in closed_items:
        offset = max(0.0, closed_ts - past_from)
        idx6 = min(3, int(offset // (6.0 * HOUR_SECONDS)))
        idx2 = min(11, int(offset // (2.0 * HOUR_SECONDS)))
        payload: dict[str, Any] | None = None
        if len(done_6h[idx6]["items"]) < _BUCKET_ITEM_CAP:
            payload = _closed_item_payload(row, closed_ts)
            done_6h[idx6]["items"].append(payload)
        if len(done_2h[idx2]["items"]) < _BUCKET_ITEM_CAP:
            if payload is None:
                payload = _closed_item_payload(row, closed_ts)
            done_2h[idx2]["items"].append(payload)
        if exact_done2h_counts is None:
            done_6h[idx6]["count"] += 1
            done_2h[idx2]["count"] += 1

    if exact_done2h_counts is not None:
        for idx2, cnt in enumerate(exact_done2h_counts):
            done_2h[idx2]["count"] = cnt
        for idx6 in range(4):
            done_6h[idx6]["count"] = sum(exact_done2h_counts[idx6 * 3 : idx6 * 3 + 3])

    started_6h = _make_buckets(4, 6)
    started_3h = _make_buckets(8, 3)
    for start_ts, item, state, live_ids in sorted(started_recent, key=lambda entry: -entry[0]):
        offset = max(0.0, start_ts - past_from)
        idx6 = min(3, int(offset // (6.0 * HOUR_SECONDS)))
        idx3 = min(7, int(offset // (3.0 * HOUR_SECONDS)))
        started_6h[idx6]["count"] += 1
        started_3h[idx3]["count"] += 1
        payload = None
        if len(started_6h[idx6]["items"]) < _BUCKET_ITEM_CAP:
            payload = _item_payload(item, state=state, live_sessions=live_ids, now=as_of)
            started_6h[idx6]["items"].append(payload)
        if len(started_3h[idx3]["items"]) < _BUCKET_ITEM_CAP:
            if payload is None:
                payload = _item_payload(item, state=state, live_sessions=live_ids, now=as_of)
            started_3h[idx3]["items"].append(payload)

    # Order projects by attention priority (waiting -> now -> done24 -> key) and resolve names only
    # for the returned project IDs.
    projects_out = [
        {"key": proj_key, "name": None, **counts}
        for proj_key, counts in proj_stats.items()
        if counts["open"] > 0 or counts["done24"] > 0 or counts["shelved"] > 0
    ]
    projects_out.sort(
        key=lambda p: (
            -(p["wait"] * 100 + p["now"] * 10 + p["done24"]),
            p["key"],
        )
    )
    source_names = {src_id: src.name for src_id, src in visible_sources.items() if src.name}
    lookup_ids = [
        str(entry["key"])
        for entry in projects_out
        if entry["key"] and not str(entry["key"]).startswith("src:")
    ]
    resolved_project_names = _resolve_project_names(
        session,
        lookup_ids,
        project_owner=project_owner,
        include_unowned_projects=include_unowned_projects,
    )
    for entry in projects_out:
        proj_key = str(entry["key"] or "")
        if not proj_key:
            entry["name"] = None
        elif proj_key.startswith("src:"):
            src_id = proj_key.removeprefix("src:")
            entry["name"] = source_names.get(src_id) or src_id
        else:
            norm = _normalize_session_id(proj_key)
            entry["name"] = (
                resolved_project_names.get(proj_key)
                or (resolved_project_names.get(norm) if norm is not None else None)
                or proj_key
            )

    sources_without_planned = sorted(sources_with_open - sources_with_planned)

    return {
        "asOf": utc_text(as_of),
        "project": project,
        "tiles": {
            "done24": done24_total,
            "done24Projects": done24_projects,
            "now": now_count,
            "otherOpen": other_open_count,
            "shelved": shelved_count,
            "stalled": stalled_count,
            "waitingTasks": waiting_tasks_count,
            "runningTasks": running_tasks_count,
        },
        "waiting": {
            "decide": [
                _item_payload(
                    item,
                    state="waiting",
                    live_sessions=live_ids,
                    now=as_of,
                    extra={
                        "waitingNote": note,
                        "at": utc_text(wait_at),
                        "stale": False,
                    },
                )
                for wait_at, item, live_ids, note in waiting_decide[:_WAITING_ITEM_CAP]
            ],
            "stalled": [
                _item_payload(
                    item,
                    state=state,
                    live_sessions=live_ids,
                    now=as_of,
                    extra={
                        "at": utc_text(act_at),
                        "inNow": was_in_now,
                        "updated": utc_text(item.updated_ts)
                        if item.updated_ts is not None
                        else None,
                        "sequence": item.sequence,
                    },
                )
                for act_at, item, state, live_ids, was_in_now in waiting_stalled[
                    :_WAITING_ITEM_CAP
                ]
            ],
        },
        "now": {
            "total": now_count,
            "items": [
                _item_payload(item, state=state, live_sessions=live_ids, now=as_of)
                for _, _, item, state, live_ids in now_entries[:now_limit]
            ],
        },
        "timeline": {
            "pastFrom": utc_text(past_from),
            "now": utc_text(as_of),
            "futureTo": utc_text(future_to),
            "done24Total": done24_total,
            "started24Total": len(started_recent),
            "closedScopes": [
                {"projectKey": key, "groupId": group_id, "name": name}
                for (key, group_id), name in sorted(closed_scopes.items())
            ],
            "done6h": done_6h,
            "done2h": done_2h,
            "started6h": started_6h,
            "started3h": started_3h,
            "earlier": {
                "count": len(earlier_in_process),
                "items": [
                    _item_payload(item, state=state, live_sessions=live_ids, now=as_of)
                    for _, item, state, live_ids in earlier_in_process[:_LIST_ITEM_CAP]
                ],
            },
            "future12h": {
                "count": len(future_12h),
                "items": [
                    _item_payload(item, state=state, live_sessions=live_ids, now=as_of)
                    for _, item, state, live_ids in future_12h[:_LIST_ITEM_CAP]
                ],
            },
            "later": {
                "count": len(later_items),
                "items": [
                    _item_payload(
                        item, state=state, live_sessions=live_ids, now=as_of, extra=extra
                    )
                    for _, _, item, state, live_ids, extra in later_items[:_LATER_ITEM_CAP]
                ],
            },
            "unplannedTodo": {
                "count": len(unplanned_todo),
                "items": [
                    _item_payload(item, state=state, live_sessions=live_ids, now=as_of)
                    for _, item, state, live_ids in unplanned_todo[:_LIST_ITEM_CAP]
                ],
            },
            "sourcesWithoutPlanned": sources_without_planned,
        },
        "projects": projects_out,
    }, pending_state
