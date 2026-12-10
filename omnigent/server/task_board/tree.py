"""Project -> series tree projection for the task board, built on scope counters."""

from __future__ import annotations

import time
from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, func, select, tuple_
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlTaskBoardItem,
    SqlTaskBoardScopeCount,
    SqlTaskBoardSessionTask,
    SqlTaskBoardSource,
)
from omnigent.server.task_board.models import NATIVE_SOURCE, OPEN_PROGRESS, utc_text
from omnigent.server.task_board.overview import (
    DAY_SECONDS,
    FUTURE_WINDOW_SECONDS,
    _classify,
    _group_display_name,
    _is_now,
    _linked_liveness,
    _normalize_session_id,
    _resolve_live_activity,
    _resolve_project_names,
    _summarize_open_row,
    active_board_marks,
)
from omnigent.stores.task_board_snapshots import is_counter_visible, is_shadow

if TYPE_CHECKING:
    from omnigent.stores.session_liveness_store import SessionLivenessStore
    from omnigent.stores.task_board_store import TaskBoardStore

_WEEK_SECONDS = 7.0 * DAY_SECONDS
_MONTH_SECONDS = 30.0 * DAY_SECONDS
_DIRECT_PROJECT_OPEN_CAP = 500


def _load_opened_project_rows(
    session: Session,
    scope_fn: Any,
    owner: str,
    project: str,
    visible_ids: list[str],
    *,
    proj_open_total: int,
    as_of: float,
    liveness_store: SessionLivenessStore | None = None,
    online_hosts: Collection[str] = (),
) -> tuple[list[SqlTaskBoardItem], bool, bool]:
    """Load open items for the single opened project via indexed queries.

    Returns ``(rows, exact, stopped_partial)`` where ``exact=True`` means every open row in
    ``project`` was loaded via ``ix_task_board_items_project_closed``, ``exact=False`` means the
    high-volume fallback queried indexed ranges, and ``stopped_partial=True`` means the
    stopped-session scan hit its per-project or batch cap.
    """
    if proj_open_total <= 0 or not visible_ids:
        return [], True, False

    if proj_open_total <= _DIRECT_PROJECT_OPEN_CAP:
        rows = list(
            session.scalars(
                select(SqlTaskBoardItem).where(
                    *scope_fn(SqlTaskBoardItem, owner),
                    SqlTaskBoardItem.project_key == project,
                    SqlTaskBoardItem.closed_key.is_(None),
                    SqlTaskBoardItem.gone_at.is_(None),
                    SqlTaskBoardItem.source_id.in_(visible_ids),
                )
            )
        )
        return [row for row in rows if row.progress in OPEN_PROGRESS], True, False

    past_from = as_of - DAY_SECONDS
    future_to = as_of + FUTURE_WINDOW_SECONDS
    seen: dict[tuple[str, str], SqlTaskBoardItem] = {}

    changed_rows = session.scalars(
        select(SqlTaskBoardItem).where(
            *scope_fn(SqlTaskBoardItem, owner),
            SqlTaskBoardItem.changed_at >= past_from,
            SqlTaskBoardItem.project_key == project,
            SqlTaskBoardItem.closed_key.is_(None),
            SqlTaskBoardItem.gone_at.is_(None),
            SqlTaskBoardItem.source_id.in_(visible_ids),
        )
    )
    for row in changed_rows:
        if row.progress in OPEN_PROGRESS:
            seen[(row.source_id, row.uid)] = row

    planned_rows = session.scalars(
        select(SqlTaskBoardItem).where(
            *scope_fn(SqlTaskBoardItem, owner),
            SqlTaskBoardItem.planned_key.is_not(None),
            SqlTaskBoardItem.planned_key > as_of,
            SqlTaskBoardItem.planned_key <= future_to,
            SqlTaskBoardItem.project_key == project,
            SqlTaskBoardItem.closed_key.is_(None),
            SqlTaskBoardItem.gone_at.is_(None),
            SqlTaskBoardItem.source_id.in_(visible_ids),
        )
    )
    for row in planned_rows:
        if row.progress in OPEN_PROGRESS:
            seen[(row.source_id, row.uid)] = row

    stopped_partial = False
    if liveness_store is not None:
        stopped_seen_keys: set[tuple[str, str]] = set()
        stopped_cursor: tuple[float, str] | None = None
        batch_limit = 500
        max_batches = 20
        for batch_idx in range(max_batches):
            page = liveness_store.stopped_ids(
                owner,
                online_hosts,
                now=as_of,
                limit=batch_limit,
                cursor=stopped_cursor,
            )
            if not page:
                break
            batch_sids = [sid for sid, _ in page]
            for row in session.scalars(
                select(SqlTaskBoardItem)
                .where(
                    *scope_fn(SqlTaskBoardItem, owner),
                    SqlTaskBoardItem.project_key == project,
                    SqlTaskBoardItem.closed_key.is_(None),
                    SqlTaskBoardItem.gone_at.is_(None),
                    SqlTaskBoardItem.source_id.in_(visible_ids),
                    SqlTaskBoardItem.progress.in_(OPEN_PROGRESS),
                    select(SqlTaskBoardSessionTask.uid)
                    .where(
                        SqlTaskBoardSessionTask.workspace_id == SqlTaskBoardItem.workspace_id,
                        SqlTaskBoardSessionTask.owner_id == SqlTaskBoardItem.owner_id,
                        SqlTaskBoardSessionTask.source_id == SqlTaskBoardItem.source_id,
                        SqlTaskBoardSessionTask.uid == SqlTaskBoardItem.uid,
                        SqlTaskBoardSessionTask.session_id.in_(batch_sids),
                    )
                    .exists(),
                )
                .limit(_DIRECT_PROJECT_OPEN_CAP + 1)
            ):
                key = (row.source_id, row.uid)
                if key in stopped_seen_keys:
                    continue
                if len(stopped_seen_keys) >= _DIRECT_PROJECT_OPEN_CAP:
                    stopped_partial = True
                    break
                stopped_seen_keys.add(key)
                seen[key] = row
            if stopped_partial:
                break
            if len(page) < batch_limit:
                break
            if batch_idx + 1 >= max_batches:
                stopped_partial = True
                break
            last_sid, last_at = page[-1]
            stopped_cursor = (last_at, last_sid)

    return list(seen.values()), False, stopped_partial


def read_task_board_tree(
    store: TaskBoardStore,
    owner: str,
    *,
    project: str | None = None,
    group: str | None = None,
    project_owner: str | None = None,
    include_unowned_projects: bool = False,
    now: float | None = None,
    liveness_store: SessionLivenessStore | None = None,
    online_hosts: Collection[str] = (),
) -> dict[str, Any]:
    """Read project -> series counts from scope counters; compute now only for opened project."""
    as_of = float(now) if now is not None else time.time()

    def _run(session: Session) -> dict[str, Any]:
        # 1. Single PK-indexed read of the owner's scope counter rows.
        proj_groups: dict[str, dict[str, int]] = {}
        for raw_pk, raw_gid, raw_open in session.execute(
            select(
                SqlTaskBoardScopeCount.project_key,
                SqlTaskBoardScopeCount.group_id,
                SqlTaskBoardScopeCount.open_n,
            ).where(*store._scope(SqlTaskBoardScopeCount, owner))
        ):
            open_n = int(raw_open)
            if open_n <= 0:
                continue
            pk = str(raw_pk or "")
            gid = str(raw_gid or "")
            proj_groups.setdefault(pk, {})[gid] = open_n

        # 2. Single PK-indexed read of visible sources (for names and source visibility).
        source_rows = list(
            session.scalars(
                select(SqlTaskBoardSource).where(
                    *store._scope(SqlTaskBoardSource, owner),
                    SqlTaskBoardSource.source_id != "",
                )
            )
        )
        visible_sources = {
            row.source_id: row
            for row in source_rows
            if not is_shadow(row) and is_counter_visible(row)
        }
        visible_ids = sorted(visible_sources)
        source_names = {src_id: src.name for src_id, src in visible_sources.items() if src.name}
        active_marks = active_board_marks(session, store._scope, owner)
        if active_marks and visible_ids:
            mark_pairs = sorted(active_marks)
            for offset in range(0, len(mark_pairs), 200):
                chunk = mark_pairs[offset : offset + 200]
                for row in session.scalars(
                    select(SqlTaskBoardItem).where(
                        *store._scope(SqlTaskBoardItem, owner),
                        tuple_(SqlTaskBoardItem.source_id, SqlTaskBoardItem.uid).in_(chunk),
                        SqlTaskBoardItem.closed_key.is_(None),
                        SqlTaskBoardItem.gone_at.is_(None),
                        SqlTaskBoardItem.source_id.in_(visible_ids),
                    )
                ):
                    if row.progress not in OPEN_PROGRESS:
                        continue
                    mark = active_marks.get((row.source_id, row.uid))
                    if mark is None or (mark[1] is not None and row.changed_at > mark[1] + 1e-6):
                        continue
                    if mark[0] == "closed":
                        pk_counts = proj_groups.get(row.project_key or "")
                        gid = row.group_id or ""
                        if pk_counts and gid in pk_counts:
                            if pk_counts[gid] <= 1:
                                del pk_counts[gid]
                            else:
                                pk_counts[gid] -= 1
                            if not pk_counts:
                                del proj_groups[row.project_key or ""]

        # 3. Resolve UUID project names only for projects present in the tree.
        project_keys = list(proj_groups.keys())
        if project is not None and project not in proj_groups:
            project_keys.append(project)
        lookup_ids = [pk for pk in project_keys if pk and not pk.startswith("src:")]
        resolved_project_names = _resolve_project_names(
            session,
            lookup_ids,
            project_owner=project_owner,
            include_unowned_projects=include_unowned_projects,
        )

        def _project_name(proj_key: str) -> str | None:
            if not proj_key:
                return None
            if proj_key.startswith("src:"):
                src_id = proj_key.removeprefix("src:")
                return source_names.get(src_id) or src_id
            norm = _normalize_session_id(proj_key)
            return (
                resolved_project_names.get(proj_key)
                or (resolved_project_names.get(norm) if norm is not None else None)
                or proj_key
            )

        # 4. Compute "now" counts and series display names ONLY for the opened project.
        opened_series_stats: dict[str, dict[str, int]] = {}
        opened_group_names: dict[str, str] = {}
        opened_totals = {
            "activeOpen": 0,
            "shelved": 0,
            "now": 0,
            "wait": 0,
            "run": 0,
            "stopped": 0,
        }
        opened_exact = True
        opened_stopped_partial = False

        if project is not None and visible_ids:
            proj_open_total = sum(proj_groups.get(project, {}).values())
            opened_rows, opened_exact, opened_stopped_partial = _load_opened_project_rows(
                session,
                store._scope,
                owner,
                project,
                visible_ids,
                proj_open_total=proj_open_total,
                as_of=as_of,
                liveness_store=liveness_store,
                online_hosts=online_hosts,
            )
            summaries = []
            for row in opened_rows:
                gid = row.group_id or ""
                if gid not in opened_group_names:
                    label = _group_display_name(row.body or {})
                    if label is not None:
                        opened_group_names[gid] = label
                summaries.append(_summarize_open_row(row))

            archived_sessions: dict[str, int | None] = {}
            if store.session_lookup is not None and summaries:
                native_session_ids: set[str] = set()
                for item in summaries:
                    for sid, _ in item.unended_native_spans:
                        norm = _normalize_session_id(sid)
                        if norm is not None:
                            native_session_ids.add(norm)
                if native_session_ids:
                    archived_sessions = store.session_lookup(session, owner, native_session_ids)

            linked_liveness = _linked_liveness(
                liveness_store, owner, summaries, online_hosts, as_of
            )
            for item in summaries:
                mark = (
                    active_marks.get((item.source_id, item.uid))
                    if item.source_id != NATIVE_SOURCE
                    else None
                )
                mark_active = mark is not None and (
                    mark[1] is None or item.changed_at <= mark[1] + 1e-6
                )
                if mark_active and mark is not None and mark[0] == "closed":
                    continue
                bucket = opened_series_stats.setdefault(
                    item.group_id,
                    {"activeOpen": 0, "shelved": 0, "now": 0, "wait": 0, "run": 0, "stopped": 0},
                )
                has_live, _live_ids, activity_ts = _resolve_live_activity(item, archived_sessions)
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
                if state == "shelved":
                    bucket["shelved"] += 1
                    opened_totals["shelved"] += 1
                    continue
                bucket["activeOpen"] += 1
                opened_totals["activeOpen"] += 1
                if _is_now(item, state, activity_ts, as_of):
                    bucket["now"] += 1
                    opened_totals["now"] += 1
                if state == "waiting":
                    bucket["wait"] += 1
                    opened_totals["wait"] += 1
                elif state == "running":
                    bucket["run"] += 1
                    opened_totals["run"] += 1
                elif state == "stopped":
                    bucket["stopped"] += 1
                    opened_totals["stopped"] += 1

        # 5. Compute series done counts ONLY when both project and group are selected.
        series_done: dict[str, Any] | None = None
        if project is not None and group is not None:
            if visible_ids:
                month_from = as_of - _MONTH_SECONDS
                week_from = as_of - _WEEK_SECONDS
                within30d_raw, within7d_raw = session.execute(
                    select(
                        func.count(),
                        # A conditional COUNT is 0 on no rows and an integer on every backend.
                        func.count(case((SqlTaskBoardItem.closed_key >= week_from, 1))),
                    ).where(
                        *store._scope(SqlTaskBoardItem, owner),
                        SqlTaskBoardItem.project_key == project,
                        SqlTaskBoardItem.group_id == group,
                        SqlTaskBoardItem.closed_key.is_not(None),
                        SqlTaskBoardItem.closed_key >= month_from,
                        SqlTaskBoardItem.closed_key <= as_of,
                        SqlTaskBoardItem.gone_at.is_(None),
                        SqlTaskBoardItem.source_id.in_(visible_ids),
                        SqlTaskBoardItem.progress.notin_(tuple(OPEN_PROGRESS)),
                    )
                ).one()
                older_row = session.scalar(
                    select(SqlTaskBoardItem.uid)
                    .where(
                        *store._scope(SqlTaskBoardItem, owner),
                        SqlTaskBoardItem.project_key == project,
                        SqlTaskBoardItem.group_id == group,
                        SqlTaskBoardItem.closed_key.is_not(None),
                        SqlTaskBoardItem.closed_key < month_from,
                        SqlTaskBoardItem.gone_at.is_(None),
                        SqlTaskBoardItem.source_id.in_(visible_ids),
                        SqlTaskBoardItem.progress.notin_(tuple(OPEN_PROGRESS)),
                    )
                    .limit(1)
                )
                series_done = {
                    "within7d": int(within7d_raw or 0),
                    "within30d": int(within30d_raw or 0),
                    "hasOlder": older_row is not None,
                }
            else:
                series_done = {"within7d": 0, "within30d": 0, "hasOlder": False}

        # 6. Build stable project -> series payload.
        projects_out: list[dict[str, Any]] = []
        for pk, groups in proj_groups.items():
            total_open = sum(groups.values())
            is_opened = project is not None and pk == project
            series_out: list[dict[str, Any]] = []
            for gid, open_n in groups.items():
                if is_opened:
                    stats = opened_series_stats.get(
                        gid,
                        {
                            "activeOpen": 0,
                            "shelved": 0,
                            "now": 0,
                            "wait": 0,
                            "run": 0,
                            "stopped": 0,
                        },
                    )
                    active_open = (
                        stats["activeOpen"] if opened_exact else max(0, open_n - stats["shelved"])
                    )
                    series_out.append(
                        {
                            "id": gid,
                            "name": opened_group_names.get(gid),
                            "open": open_n,
                            "activeOpen": active_open,
                            "shelved": stats["shelved"],
                            "now": stats["now"],
                            "wait": stats["wait"],
                            "run": stats["run"],
                            **(
                                {"stopped": stats["stopped"]} if liveness_store is not None else {}
                            ),
                        }
                    )
                else:
                    series_out.append(
                        {
                            "id": gid,
                            "name": None,
                            "open": open_n,
                            "activeOpen": None,
                            "shelved": None,
                            "now": None,
                            "wait": None,
                            "run": None,
                        }
                    )

            if is_opened:
                series_out.sort(
                    key=lambda s: (
                        -(((s.get("stopped") or 0) or (s["wait"] or 0)) * 100 + (s["now"] or 0)),
                        -(s["activeOpen"] or 0),
                        (s["name"] or s["id"]).lower(),
                        s["id"],
                    )
                )
            else:
                series_out.sort(
                    key=lambda s: (-s["open"], (s["name"] or s["id"]).lower(), s["id"])
                )

            proj_name = _project_name(pk)
            if is_opened:
                proj_active_open = (
                    opened_totals["activeOpen"]
                    if opened_exact
                    else max(0, total_open - opened_totals["shelved"])
                )
                projects_out.append(
                    {
                        "key": pk,
                        "name": proj_name,
                        "open": total_open,
                        "activeOpen": proj_active_open,
                        "shelved": opened_totals["shelved"],
                        "now": opened_totals["now"],
                        "wait": opened_totals["wait"],
                        "run": opened_totals["run"],
                        **(
                            {
                                "stopped": opened_totals["stopped"],
                                **({"stoppedPartial": True} if opened_stopped_partial else {}),
                            }
                            if liveness_store is not None
                            else {}
                        ),
                        "nowComputed": True,
                        "series": series_out,
                    }
                )
            else:
                projects_out.append(
                    {
                        "key": pk,
                        "name": proj_name,
                        "open": total_open,
                        "activeOpen": None,
                        "shelved": None,
                        "now": None,
                        "wait": None,
                        "run": None,
                        "nowComputed": False,
                        "series": series_out,
                    }
                )

        # Keep project ordering stable across accordion opens so clicking never jumps rows.
        projects_out.sort(
            key=lambda p: (
                -p["open"],
                (p["name"] or p["key"]).lower(),
                p["key"],
            )
        )

        return {
            "asOf": utc_text(as_of),
            "openProject": project,
            "openGroup": group,
            "projects": projects_out,
            "seriesDone": series_done,
        }

    return store._read("read_task_tree", _run)
