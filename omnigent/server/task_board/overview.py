"""Overview and timeline projection for the task board, built on indexed ranges."""

from __future__ import annotations

import math
import threading
import time
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlTaskBoardCloseHour,
    SqlTaskBoardItem,
    SqlTaskBoardSource,
    current_workspace_id,
)
from omnigent.server.task_board.models import (
    NATIVE_SOURCE,
    OPEN_PROGRESS,
    utc_text,
    utc_timestamp,
)
from omnigent.stores.task_board_snapshots import is_counter_visible, is_shadow, source_pin

if TYPE_CHECKING:
    from omnigent.stores.task_board_store import TaskBoardStore

HOUR_SECONDS = 3600.0
DAY_SECONDS = 24.0 * HOUR_SECONDS
FUTURE_WINDOW_SECONDS = 12.0 * HOUR_SECONDS
STALLED_THRESHOLD_SECONDS = 72.0 * HOUR_SECONDS
STALE_WAITING_SECONDS = 24.0 * HOUR_SECONDS

_INDEX_OVERLAP_SECONDS = 60.0
_INDEX_REBUILD_SECONDS = 3600.0
_BUCKET_ITEM_CAP = 40
_CLOSED_24H_ITEM_CAP = 200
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
    has_live_span: bool
    live_session_ids: tuple[str, ...]
    worked_session_ids: tuple[str, ...]
    last_activity_ts: float | None
    started_ts: float | None
    updated_ts: float | None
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

    live_sessions: list[str] = []
    worked_sessions: list[str] = []
    has_live_span = False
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
                    has_live_span = True
                    if sid_clean not in live_sessions:
                        live_sessions.append(sid_clean)
            elif not span.get("to"):
                has_live_span = True

    display = body.get("omnigent.ai:sourceDisplay")
    if isinstance(display, Mapping):
        sessions = display.get("sessions")
        if isinstance(sessions, list):
            for sess in sessions:
                if not isinstance(sess, Mapping):
                    continue
                if sess.get("status") == "running":
                    has_live_span = True
                    sid = sess.get("id")
                    if isinstance(sid, str) and sid and sid not in live_sessions:
                        live_sessions.append(sid)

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
        has_live_span=has_live_span,
        live_session_ids=tuple(live_sessions),
        worked_session_ids=tuple(worked_sessions),
        last_activity_ts=last_activity_ts,
        started_ts=started_ts,
        updated_ts=updated_ts,
        changed_at=float(row.changed_at),
        start_ts=start_ts,
        due_ts=due_ts,
        recur_summary=_recurrence_summary(body),
        has_continue_after=bool(body.get("omnigent.ai:continueAfter")),
    )


@dataclass
class _OwnerOverviewState:
    rebuilt_at: float
    watermark: float = 0.0
    source_meta: dict[str, tuple[str | None, str | None, str | None, str | None]] = field(
        default_factory=dict
    )
    items: dict[tuple[str, str], _OpenItemSummary] = field(default_factory=dict)


def _source_last_write_time(source: SqlTaskBoardSource) -> str | None:
    last_write = source.last_write
    if isinstance(last_write, Mapping):
        raw = last_write.get("time")
        if isinstance(raw, str) and raw:
            return raw
    return None


class OverviewOpenIndex:
    """Per-owner incremental index of open visible task summaries.

    Cold build reads only ``closed_key IS NULL`` (using ``ix_task_board_items_closed_key``);
    warm refreshes read only rows with ``changed_at >= watermark`` (using
    ``ix_task_board_items_changed``).
    """

    def __init__(
        self,
        *,
        overlap_seconds: float = _INDEX_OVERLAP_SECONDS,
        rebuild_seconds: float = _INDEX_REBUILD_SECONDS,
    ) -> None:
        self._overlap = overlap_seconds
        self._rebuild = rebuild_seconds
        self._lock = threading.Lock()
        self._owners: dict[tuple[int, str], _OwnerOverviewState] = {}

    def invalidate_owner(self, owner: str) -> None:
        key = (current_workspace_id(), owner)
        with self._lock:
            self._owners.pop(key, None)

    def sync(
        self,
        session: Session,
        scope_fn: Any,
        owner: str,
        visible_sources: dict[str, SqlTaskBoardSource],
        wall_now: float,
    ) -> list[_OpenItemSummary]:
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
        with self._lock:
            state = self._owners.get(key)
            full = state is None or wall_now - state.rebuilt_at >= self._rebuild
            if not visible_ids:
                self._owners[key] = _OwnerOverviewState(
                    rebuilt_at=wall_now,
                    watermark=max(0.0, wall_now - self._overlap),
                    source_meta={},
                    items={},
                )
                return []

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
                self._owners[key] = _OwnerOverviewState(
                    rebuilt_at=wall_now,
                    watermark=max(0.0, wall_now - self._overlap),
                    source_meta=source_meta,
                    items=items,
                )
                return list(items.values())

            # Reconcile removed, generation-changed, project-reassigned, or backdated sources.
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

            if removed_sources:
                state.items = {k: v for k, v in state.items.items() if k[0] not in removed_sources}
            if reassigned_projects:
                state.items = {
                    k: (
                        replace(v, project_key=reassigned_projects[k[0]])
                        if k[0] in reassigned_projects
                        else v
                    )
                    for k, v in state.items.items()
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
                    state.items[item_key] = _summarize_open_row(row)
                else:
                    state.items.pop(item_key, None)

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
                        state.items[(row.source_id, row.uid)] = _summarize_open_row(row)

            state.source_meta = source_meta
            state.watermark = max(0.0, wall_now - self._overlap)
            return list(state.items.values())


# custom-lint: disable-next=workspace-scoped-cache -- inner dict keys by (workspace_id, owner)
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
    now: float | None = None,
    now_limit: int = 50,
    open_index: OverviewOpenIndex | None = None,
) -> dict[str, Any]:
    """Read overview counts, waiting lists, timeline buckets, and project progress."""
    index = open_index if open_index is not None else overview_index_for_store(store)
    return store._read(
        "read_task_overview",
        lambda session: build_overview(
            session,
            store._scope,
            index,
            owner,
            project=project,
            now=now,
            now_limit=now_limit,
        ),
    )


def _item_payload(
    item: _OpenItemSummary,
    *,
    state: str,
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
        "liveSessions": list(item.live_session_ids),
        "workedSessions": list(item.worked_session_ids),
    }
    if item.last_activity_ts is not None:
        payload["lastActivity"] = utc_text(item.last_activity_ts)
    if item.started_ts is not None:
        payload["startedAt"] = utc_text(item.started_ts)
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


def _classify(item: _OpenItemSummary, now: float) -> str:
    if item.shelved:
        return "shelved"
    if item.waiting_on == "user":
        return "waiting"
    if item.has_live_span:
        return "running"
    if item.progress == "in-process":
        if (
            item.last_activity_ts is not None
            and (now - item.last_activity_ts) > STALLED_THRESHOLD_SECONDS
        ):
            return "stalled"
        return "doing"
    return "todo"


def _is_now(item: _OpenItemSummary, state: str, now: float) -> bool:
    if item.shelved:
        return False
    if state in {"waiting", "running"}:
        return True
    future_at = item.future_planned_at(now)
    if future_at is not None and future_at <= now + FUTURE_WINDOW_SECONDS:
        return True
    recent_candidates = [ts for ts in (item.updated_ts, item.last_activity_ts) if ts is not None]
    recent_ts = max(recent_candidates) if recent_candidates else item.changed_at
    return (now - recent_ts) <= DAY_SECONDS


def build_overview(
    session: Session,
    scope_fn: Any,
    open_index: OverviewOpenIndex,
    owner: str,
    *,
    project: str | None = None,
    now: float | None = None,
    now_limit: int = 50,
) -> dict[str, Any]:
    """Assemble the overview and timeline projection using indexed reads only."""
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

    open_items_all = open_index.sync(session, scope_fn, owner, visible_sources, wall_now)
    open_items = (
        [item for item in open_items_all if item.project_key == project]
        if project is not None
        else open_items_all
    )

    # Read 24h close counters via ix_task_board_close_hours_owner_hour.
    from_hour = math.floor(past_from / HOUR_SECONDS) * int(HOUR_SECONDS)
    to_hour = math.floor(as_of / HOUR_SECONDS) * int(HOUR_SECONDS)
    hour_stmt = select(
        SqlTaskBoardCloseHour.hour_utc,
        SqlTaskBoardCloseHour.project_key,
        SqlTaskBoardCloseHour.closed_n,
    ).where(
        *scope_fn(SqlTaskBoardCloseHour, owner),
        SqlTaskBoardCloseHour.hour_utc >= from_hour,
        SqlTaskBoardCloseHour.hour_utc <= to_hour,
    )
    if project is not None:
        hour_stmt = hour_stmt.where(SqlTaskBoardCloseHour.project_key == project)
    hour_rows = session.execute(hour_stmt).all()
    counter_done24_by_project: dict[str, int] = {}
    counter_done24_total = 0
    for _hour_utc, proj_key, closed_n in hour_rows:
        count = int(closed_n)
        if count <= 0:
            continue
        counter_done24_total += count
        counter_done24_by_project[str(proj_key)] = (
            counter_done24_by_project.get(str(proj_key), 0) + count
        )

    # Read past-24h closed items for exact timeline bucketing (index ix_task_board_items_closed_key
    # or ix_task_board_items_project_closed).
    closed_items: list[tuple[SqlTaskBoardItem, float]] = []
    closed_truncated = False
    if visible_sources:
        closed_stmt = select(SqlTaskBoardItem).where(
            *scope_fn(SqlTaskBoardItem, owner),
            SqlTaskBoardItem.closed_key.is_not(None),
            SqlTaskBoardItem.closed_key >= past_from,
            SqlTaskBoardItem.closed_key <= as_of,
            SqlTaskBoardItem.gone_at.is_(None),
            SqlTaskBoardItem.source_id.in_(sorted(visible_sources)),
        )
        if project is not None:
            closed_stmt = closed_stmt.where(SqlTaskBoardItem.project_key == project)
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

    if closed_truncated:
        done24_total = max(counter_done24_total, len(closed_items))
        for proj_key, count in counter_done24_by_project.items():
            _proj(proj_key)["done24"] = count
        done24_projects = sum(1 for c in counter_done24_by_project.values() if c > 0)
    else:
        done24_total = len(closed_items)
        done24_proj_set: set[str] = set()
        for row, _ in closed_items:
            pk = row.project_key or ""
            _proj(pk)["done24"] += 1
            done24_proj_set.add(pk)
        done24_projects = len(done24_proj_set)

    # Classify open items into tiles, waiting-by-kind, now list, timeline segments, and projects.
    waiting_decide: list[tuple[float, dict[str, Any]]] = []
    waiting_stalled: list[tuple[float, dict[str, Any]]] = []
    now_entries: list[tuple[int, float, dict[str, Any]]] = []
    started_recent: list[tuple[float, dict[str, Any]]] = []
    earlier_in_process: list[tuple[float, dict[str, Any]]] = []
    future_12h: list[tuple[float, dict[str, Any]]] = []
    later_items: list[tuple[int, float, dict[str, Any]]] = []
    unplanned_todo: list[tuple[float, dict[str, Any]]] = []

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
        if item.source_id != NATIVE_SOURCE:
            sources_with_open.add(item.source_id)
            if item.has_any_planned():
                sources_with_planned.add(item.source_id)

        state = _classify(item, as_of)
        proj_bucket = _proj(item.project_key)

        if state == "shelved":
            shelved_count += 1
            proj_bucket["shelved"] += 1
            continue

        proj_bucket["open"] += 1
        in_now = _is_now(item, state, as_of)
        if in_now:
            now_count += 1
            proj_bucket["now"] += 1
        else:
            other_open_count += 1
            proj_bucket["rest"] += 1

        if state == "waiting":
            waiting_tasks_count += 1
            proj_bucket["wait"] += 1
            wait_at = item.waiting_since_ts or item.updated_ts or item.changed_at
            stale = (
                not item.has_live_span
                and bool(item.worked_session_ids)
                and (as_of - wait_at) > STALE_WAITING_SECONDS
            )
            waiting_decide.append(
                (
                    wait_at,
                    _item_payload(
                        item,
                        state=state,
                        now=as_of,
                        extra={
                            "waitingNote": item.waiting_note or item.title,
                            "at": utc_text(wait_at),
                            "stale": stale,
                        },
                    ),
                )
            )
        elif state == "running":
            running_tasks_count += 1
            proj_bucket["run"] += 1
        elif state == "stalled":
            stalled_count += 1
            proj_bucket["stalled"] += 1
            act_at = item.last_activity_ts or item.updated_ts or item.changed_at
            waiting_stalled.append(
                (
                    act_at,
                    _item_payload(
                        item,
                        state=state,
                        now=as_of,
                        extra={"at": utc_text(act_at)},
                    ),
                )
            )

        if in_now:
            sort_ts = item.last_activity_ts or item.updated_ts or item.changed_at
            now_entries.append(
                (
                    state_rank.get(state, 5),
                    -sort_ts,
                    _item_payload(item, state=state, now=as_of),
                )
            )

        # Timeline: past 24h starts vs earlier in-process.
        if item.progress == "in-process":
            if item.started_ts is not None and past_from <= item.started_ts <= as_of:
                started_recent.append(
                    (item.started_ts, _item_payload(item, state=state, now=as_of))
                )
            else:
                ref_ts = item.started_ts or item.updated_ts or item.changed_at
                if ref_ts < past_from:
                    earlier_in_process.append(
                        (ref_ts, _item_payload(item, state=state, now=as_of))
                    )

        # Timeline: future 12h vs later / recurring / deferred vs unplanned todo.
        future_at = item.future_planned_at(as_of)
        if future_at is not None:
            if future_at <= future_to:
                future_12h.append((future_at, _item_payload(item, state=state, now=as_of)))
            else:
                later_items.append(
                    (
                        0,
                        future_at,
                        _item_payload(
                            item,
                            state=state,
                            now=as_of,
                            extra={"laterKind": "planned"},
                        ),
                    )
                )
        elif item.recur_summary:
            later_items.append(
                (
                    1,
                    item.changed_at,
                    _item_payload(
                        item,
                        state=state,
                        now=as_of,
                        extra={"laterKind": "recurring", "recurText": item.recur_summary},
                    ),
                )
            )
        elif item.has_continue_after:
            later_items.append(
                (
                    2,
                    item.changed_at,
                    _item_payload(
                        item,
                        state=state,
                        now=as_of,
                        extra={"laterKind": "deferred"},
                    ),
                )
            )
        elif state == "todo":
            unplanned_todo.append(
                (
                    item.updated_ts or item.changed_at,
                    _item_payload(item, state=state, now=as_of),
                )
            )

    waiting_decide.sort(key=lambda pair: pair[0])
    waiting_stalled.sort(key=lambda pair: pair[0])
    now_entries.sort(key=lambda entry: (entry[0], entry[1]))
    future_12h.sort(key=lambda pair: pair[0])
    later_items.sort(key=lambda entry: (entry[0], entry[1]))
    earlier_in_process.sort(key=lambda pair: pair[0])
    unplanned_todo.sort(key=lambda pair: -pair[0])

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
        payload = _closed_item_payload(row, closed_ts)
        done_6h[idx6]["count"] += 1
        if len(done_6h[idx6]["items"]) < _BUCKET_ITEM_CAP:
            done_6h[idx6]["items"].append(payload)
        done_2h[idx2]["count"] += 1
        if len(done_2h[idx2]["items"]) < _BUCKET_ITEM_CAP:
            done_2h[idx2]["items"].append(payload)

    started_6h = _make_buckets(4, 6)
    started_3h = _make_buckets(8, 3)
    for start_ts, payload in sorted(started_recent, key=lambda pair: -pair[0]):
        offset = max(0.0, start_ts - past_from)
        idx6 = min(3, int(offset // (6.0 * HOUR_SECONDS)))
        idx3 = min(7, int(offset // (3.0 * HOUR_SECONDS)))
        started_6h[idx6]["count"] += 1
        if len(started_6h[idx6]["items"]) < _BUCKET_ITEM_CAP:
            started_6h[idx6]["items"].append(payload)
        started_3h[idx3]["count"] += 1
        if len(started_3h[idx3]["items"]) < _BUCKET_ITEM_CAP:
            started_3h[idx3]["items"].append(payload)

    # Order projects by attention priority (waiting -> now -> done24 -> key).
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
            "decide": [item for _, item in waiting_decide],
            "stalled": [item for _, item in waiting_stalled],
        },
        "now": {
            "total": now_count,
            "items": [item for _, _, item in now_entries[:now_limit]],
        },
        "timeline": {
            "pastFrom": utc_text(past_from),
            "now": utc_text(as_of),
            "futureTo": utc_text(future_to),
            "done24Total": done24_total,
            "started24Total": len(started_recent),
            "done6h": done_6h,
            "done2h": done_2h,
            "started6h": started_6h,
            "started3h": started_3h,
            "earlier": {
                "count": len(earlier_in_process),
                "items": [item for _, item in earlier_in_process[:_LIST_ITEM_CAP]],
            },
            "future12h": {
                "count": len(future_12h),
                "items": [item for _, item in future_12h[:_LIST_ITEM_CAP]],
            },
            "later": {
                "count": len(later_items),
                "items": [item for _, _, item in later_items[:_LATER_ITEM_CAP]],
            },
            "unplannedTodo": {
                "count": len(unplanned_todo),
                "items": [item for _, item in unplanned_todo[:_LIST_ITEM_CAP]],
            },
            "sourcesWithoutPlanned": sources_without_planned,
        },
        "projects": projects_out,
        "_sourceNames": {src_id: src.name for src_id, src in visible_sources.items() if src.name},
    }
