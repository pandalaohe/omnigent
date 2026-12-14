"""Per-user project and series follows with write-time auto-unfollow."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlTaskBoardAttentionEvent,
    SqlTaskBoardFollow,
    SqlTaskBoardScopeCount,
    SqlTaskBoardSource,
    current_workspace_id,
)
from omnigent.db.utils import run_write_transaction
from omnigent.server.task_board.models import ReportError, utc_text
from omnigent.server.task_board.overview import _normalize_session_id, _resolve_project_names

if TYPE_CHECKING:
    from omnigent.stores.task_board_store import TaskBoardStore

FOLLOW_SCOPE_KINDS = frozenset({"project", "series"})
FOLLOW_NOTICE_REF = "follow:auto_unfollow"
FOLLOW_NOTICE_KIND = "auto_unfollow"
FOLLOW_NOTICE_LIMIT = 50
_MAX_PROJECT_KEY = 72
_MAX_GROUP_ID = 64
_BATCH_CHUNK = 250


def _legacy_deterministic_notice_id(scope_kind: str, scope_id: str) -> str:
    digest = hashlib.sha256(f"{scope_kind}:{scope_id}".encode()).hexdigest()[:32]
    return f"f:{digest}"


def make_follow_notice_prefix(scope_kind: str, scope_id: str) -> str:
    """Alphanumeric PK-range prefix for all notices belonging to (scope_kind, scope_id)."""
    digest = hashlib.sha256(f"{scope_kind}:{scope_id}".encode()).hexdigest()[:32]
    return f"f{digest}"


def make_follow_notice_id(scope_kind: str, scope_id: str) -> str:
    """Unique per-event notice event_id carrying an indexed scope prefix."""
    return f"{make_follow_notice_prefix(scope_kind, scope_id)}a{uuid.uuid4().hex[:16]}"


def _delete_scope_follow_notices(
    session: Session,
    *,
    ws: int,
    owner: str,
    scope_kind: str,
    scope_id: str,
    check_legacy_window: bool = False,
) -> int:
    """Delete pending notices for one scope via PK range scan (plus bounded legacy fallback)."""
    prefix = make_follow_notice_prefix(scope_kind, scope_id)
    rows = list(
        session.scalars(
            select(SqlTaskBoardAttentionEvent).where(
                SqlTaskBoardAttentionEvent.workspace_id == ws,
                SqlTaskBoardAttentionEvent.owner_id == owner,
                SqlTaskBoardAttentionEvent.ref == FOLLOW_NOTICE_REF,
                SqlTaskBoardAttentionEvent.event_id >= prefix,
                SqlTaskBoardAttentionEvent.event_id < f"{prefix}z",
            )
        )
    )
    deleted = 0
    for row in rows:
        payload = row.payload or {}
        if (
            row.kind == FOLLOW_NOTICE_KIND
            and payload.get("scope_kind") == scope_kind
            and payload.get("scope_id") == scope_id
        ):
            session.delete(row)
            deleted += 1

    # Also consume any pre-prefix deterministic id ("f:<digest>") by O(1) PK lookup.
    legacy_det = session.get(
        SqlTaskBoardAttentionEvent,
        (ws, owner, FOLLOW_NOTICE_REF, _legacy_deterministic_notice_id(scope_kind, scope_id)),
    )
    if legacy_det is not None and legacy_det.kind == FOLLOW_NOTICE_KIND:
        session.delete(legacy_det)
        deleted += 1

    if check_legacy_window and deleted == 0:
        # Bounded O(1) check of the visible top-50 index window for pre-fix UUID notice rows.
        recent = session.scalars(
            select(SqlTaskBoardAttentionEvent)
            .where(
                SqlTaskBoardAttentionEvent.workspace_id == ws,
                SqlTaskBoardAttentionEvent.owner_id == owner,
                SqlTaskBoardAttentionEvent.ref == FOLLOW_NOTICE_REF,
                SqlTaskBoardAttentionEvent.kind == FOLLOW_NOTICE_KIND,
            )
            .order_by(
                SqlTaskBoardAttentionEvent.time.desc(),
                SqlTaskBoardAttentionEvent.event_id.desc(),
            )
            .limit(FOLLOW_NOTICE_LIMIT)
        )
        for row in recent:
            payload = row.payload or {}
            if payload.get("scope_kind") == scope_kind and payload.get("scope_id") == scope_id:
                session.delete(row)
                deleted += 1
    return deleted


def _replace_follow_notice(
    session: Session,
    *,
    ws: int,
    owner: str,
    scope_kind: str,
    scope_id: str,
    now: float,
    actor: str,
    payload: dict[str, Any],
) -> None:
    _delete_scope_follow_notices(
        session, ws=ws, owner=owner, scope_kind=scope_kind, scope_id=scope_id
    )
    session.add(
        SqlTaskBoardAttentionEvent(
            workspace_id=ws,
            owner_id=owner,
            ref=FOLLOW_NOTICE_REF,
            event_id=make_follow_notice_id(scope_kind, scope_id),
            time=now,
            actor=actor,
            kind=FOLLOW_NOTICE_KIND,
            payload=payload,
        )
    )


def _fetch_follows_by_ids(
    session: Session,
    *,
    ws: int,
    owner: str,
    scope_kind: str,
    scope_ids: list[str],
) -> dict[str, SqlTaskBoardFollow]:
    if not scope_ids:
        return {}
    found: dict[str, SqlTaskBoardFollow] = {}
    for offset in range(0, len(scope_ids), _BATCH_CHUNK):
        chunk = scope_ids[offset : offset + _BATCH_CHUNK]
        rows = session.scalars(
            select(SqlTaskBoardFollow).where(
                SqlTaskBoardFollow.workspace_id == ws,
                SqlTaskBoardFollow.owner_id == owner,
                SqlTaskBoardFollow.scope_kind == scope_kind,
                SqlTaskBoardFollow.scope_id.in_(chunk),
            )
        )
        for row in rows:
            found[row.scope_id] = row
    return found


def make_follow_scope_id(scope_kind: str, project_key: str, group_id: str | None = None) -> str:
    """Build the canonical scope_id for a project or series follow."""
    if scope_kind == "project":
        return project_key
    if scope_kind == "series":
        return f"{project_key}|{group_id or ''}"
    raise ReportError("bad_value", "scope_kind", "Expected project or series")


def parse_follow_scope_id(scope_kind: str, scope_id: str) -> tuple[str, str | None]:
    """Validate and split a follow scope into (project_key, group_id | None)."""
    if scope_kind not in FOLLOW_SCOPE_KINDS:
        raise ReportError("bad_value", "scope_kind", "Expected project or series")
    if not isinstance(scope_id, str) or len(scope_id) > 160:
        raise ReportError("bad_value", "scope_id", "Invalid scope id")
    if scope_kind == "project":
        if "|" in scope_id or len(scope_id) > _MAX_PROJECT_KEY:
            raise ReportError("bad_value", "scope_id", "Invalid project scope id")
        return scope_id, None
    project_key, sep, group_id = scope_id.partition("|")
    if not sep or len(project_key) > _MAX_PROJECT_KEY or len(group_id) > _MAX_GROUP_ID:
        raise ReportError("bad_value", "scope_id", "Series scope id must be '<project>|<group>'")
    return project_key, group_id


def _split_stored_scope(scope_kind: str, scope_id: str) -> tuple[str, str | None]:
    if scope_kind == "series":
        project_key, sep, group_id = scope_id.partition("|")
        return (project_key, group_id) if sep else (scope_id, "")
    return scope_id, None


def _resolve_scope_labels(
    session: Session,
    store: TaskBoardStore,
    owner: str,
    project_keys: Iterable[str],
    *,
    project_owner: str | None,
    include_unowned_projects: bool,
) -> tuple[dict[str, str], dict[str, str]]:
    """Resolve human labels only for the project keys referenced by follows/notices."""
    uuid_keys: list[str] = []
    src_ids: list[str] = []
    seen_uuid: set[str] = set()
    seen_src: set[str] = set()
    for pk in project_keys:
        if not pk:
            continue
        if pk.startswith("src:"):
            src_id = pk.removeprefix("src:")
            if src_id and src_id not in seen_src:
                seen_src.add(src_id)
                src_ids.append(src_id)
        elif pk not in seen_uuid:
            seen_uuid.add(pk)
            uuid_keys.append(pk)

    project_names = (
        _resolve_project_names(
            session,
            uuid_keys,
            project_owner=project_owner,
            include_unowned_projects=include_unowned_projects,
        )
        if uuid_keys
        else {}
    )
    source_names: dict[str, str] = {}
    if src_ids:
        for src_id, name in session.execute(
            select(SqlTaskBoardSource.source_id, SqlTaskBoardSource.name).where(
                *store._scope(SqlTaskBoardSource, owner),
                SqlTaskBoardSource.source_id.in_(src_ids),
            )
        ):
            if src_id and name:
                source_names[str(src_id)] = str(name)
    return project_names, source_names


def _project_label(
    project_key: str, project_names: Mapping[str, str], source_names: Mapping[str, str]
) -> str | None:
    if not project_key:
        return None
    if project_key.startswith("src:"):
        src_id = project_key.removeprefix("src:")
        return source_names.get(src_id) or src_id
    norm = _normalize_session_id(project_key)
    return (
        project_names.get(project_key)
        or (project_names.get(norm) if norm is not None else None)
        or project_key
    )


def _serialize_follow(
    row: SqlTaskBoardFollow,
    project_names: Mapping[str, str],
    source_names: Mapping[str, str],
) -> dict[str, Any]:
    project_key, group_id = _split_stored_scope(row.scope_kind, row.scope_id)
    proj_label = _project_label(project_key, project_names, source_names)
    label = proj_label if row.scope_kind == "project" else (group_id or None)
    return {
        "scope_kind": row.scope_kind,
        "scope_id": row.scope_id,
        "project_key": project_key,
        "group_id": group_id,
        "label": label,
        "project_label": proj_label,
        "created_at": utc_text(row.created_at),
        "keep_until_new": bool(row.keep_until_new),
    }


def reconcile_follows_after_write(
    session: Session,
    owner: str,
    *,
    opened_scopes: Iterable[tuple[str, str]],
    closed_scopes: Iterable[tuple[str, str]],
    now: float,
    actor: str,
    group_labels: Mapping[tuple[str, str], str] | None = None,
    source_label: str | None = None,
) -> int:
    """Clear keep_until_new on newly opened scopes and auto-unfollow scopes reaching open_n == 0.

    Follow lookups are batched by PK prefix so reports touching many scopes run constant queries
    when the owner has no matching follows.
    """
    opened = set(opened_scopes)
    closed = set(closed_scopes)
    touched = opened | closed
    if not touched:
        return 0

    ws = current_workspace_id()
    series_ids = sorted({make_follow_scope_id("series", pk, gid) for pk, gid in touched})
    project_ids = sorted({pk for pk, _ in touched})

    series_follows = _fetch_follows_by_ids(
        session, ws=ws, owner=owner, scope_kind="series", scope_ids=series_ids
    )
    project_follows = _fetch_follows_by_ids(
        session, ws=ws, owner=owner, scope_kind="project", scope_ids=project_ids
    )
    if not series_follows and not project_follows:
        return 0

    # 1. A new open item in a scope clears keep_until_new so future completion auto-unfollows.
    if opened:
        for project_key, group_id in opened:
            series_follow = series_follows.get(
                make_follow_scope_id("series", project_key, group_id)
            )
            if series_follow is not None and series_follow.keep_until_new:
                series_follow.keep_until_new = False
        for project_key in {pk for pk, _ in opened}:
            proj_follow = project_follows.get(project_key)
            if proj_follow is not None and proj_follow.keep_until_new:
                proj_follow.keep_until_new = False

    if not closed:
        return 0

    unfollowed = 0
    labels = group_labels or {}

    # 2. Auto-unfollow series scopes whose open_n reached 0 in this write.
    candidate_series: list[tuple[str, str, str, SqlTaskBoardFollow]] = []
    for project_key, group_id in sorted(closed):
        series_id = make_follow_scope_id("series", project_key, group_id)
        series_follow = series_follows.get(series_id)
        if series_follow is not None and not series_follow.keep_until_new:
            candidate_series.append((project_key, group_id, series_id, series_follow))

    if candidate_series:
        for project_key, group_id, series_id, series_follow in candidate_series:
            counter = session.get(SqlTaskBoardScopeCount, (ws, owner, project_key, group_id))
            if counter is not None and counter.open_n > 0:
                continue
            session.delete(series_follow)
            _replace_follow_notice(
                session,
                ws=ws,
                owner=owner,
                scope_kind="series",
                scope_id=series_id,
                now=now,
                actor=actor,
                payload={
                    "scope_kind": "series",
                    "scope_id": series_id,
                    "project_key": project_key,
                    "group_id": group_id,
                    "label": labels.get((project_key, group_id)) or (group_id or None),
                },
            )
            unfollowed += 1

    # 3. Auto-unfollow projects when a non-kept follow exists and no series has open_n > 0.
    candidate_project_follows: list[tuple[str, SqlTaskBoardFollow]] = []
    for project_key in sorted({pk for pk, _ in closed}):
        proj_follow = project_follows.get(project_key)
        if proj_follow is not None and not proj_follow.keep_until_new:
            candidate_project_follows.append((project_key, proj_follow))

    if candidate_project_follows:
        session.flush()
        for project_key, proj_follow in candidate_project_follows:
            remaining = session.scalar(
                select(SqlTaskBoardScopeCount.group_id)
                .where(
                    SqlTaskBoardScopeCount.workspace_id == ws,
                    SqlTaskBoardScopeCount.owner_id == owner,
                    SqlTaskBoardScopeCount.project_key == project_key,
                    SqlTaskBoardScopeCount.open_n > 0,
                )
                .limit(1)
            )
            if remaining is not None:
                continue
            session.delete(proj_follow)
            stored_label = (
                (source_label or project_key.removeprefix("src:"))
                if project_key.startswith("src:")
                else None
            )
            _replace_follow_notice(
                session,
                ws=ws,
                owner=owner,
                scope_kind="project",
                scope_id=project_key,
                now=now,
                actor=actor,
                payload={
                    "scope_kind": "project",
                    "scope_id": project_key,
                    "project_key": project_key,
                    "group_id": None,
                    "label": stored_label,
                },
            )
            unfollowed += 1

    return unfollowed


def read_task_board_follows(
    store: TaskBoardStore,
    owner: str,
    *,
    project_owner: str | None = None,
    include_unowned_projects: bool = False,
) -> dict[str, Any]:
    """Read the owner's follows and pending one-shot auto-unfollow notices via PK index scans."""

    def _run(session: Session) -> dict[str, Any]:
        follow_rows = list(
            session.scalars(
                select(SqlTaskBoardFollow)
                .where(*store._scope(SqlTaskBoardFollow, owner))
                .order_by(
                    SqlTaskBoardFollow.created_at.asc(),
                    SqlTaskBoardFollow.scope_kind.asc(),
                    SqlTaskBoardFollow.scope_id.asc(),
                )
            )
        )
        notice_rows = list(
            session.scalars(
                select(SqlTaskBoardAttentionEvent)
                .where(
                    *store._scope(SqlTaskBoardAttentionEvent, owner),
                    SqlTaskBoardAttentionEvent.ref == FOLLOW_NOTICE_REF,
                    SqlTaskBoardAttentionEvent.kind == FOLLOW_NOTICE_KIND,
                )
                .order_by(
                    SqlTaskBoardAttentionEvent.time.desc(),
                    SqlTaskBoardAttentionEvent.event_id.desc(),
                )
                .limit(FOLLOW_NOTICE_LIMIT)
            )
        )

        project_keys: list[str] = []
        for row in follow_rows:
            pk, _ = _split_stored_scope(row.scope_kind, row.scope_id)
            project_keys.append(pk)
        for ev in notice_rows:
            pk = ev.payload.get("project_key")
            if isinstance(pk, str):
                project_keys.append(pk)

        project_names, source_names = _resolve_scope_labels(
            session,
            store,
            owner,
            project_keys,
            project_owner=project_owner,
            include_unowned_projects=include_unowned_projects,
        )

        follows = [_serialize_follow(row, project_names, source_names) for row in follow_rows]
        notices: list[dict[str, Any]] = []
        for ev in notice_rows:
            payload = ev.payload or {}
            scope_kind = str(payload.get("scope_kind") or "project")
            scope_id = str(payload.get("scope_id") or "")
            project_key = str(payload.get("project_key") or "")
            raw_group = payload.get("group_id")
            group_id = str(raw_group) if isinstance(raw_group, str) else None
            stored_label = payload.get("label") if isinstance(payload.get("label"), str) else None
            proj_label = _project_label(project_key, project_names, source_names)
            label = (
                (proj_label or stored_label)
                if scope_kind == "project"
                else (stored_label or (group_id or None))
            )
            notices.append(
                {
                    "id": ev.event_id,
                    "time": utc_text(ev.time),
                    "scope_kind": scope_kind,
                    "scope_id": scope_id,
                    "project_key": project_key,
                    "group_id": group_id,
                    "label": label,
                    "project_label": proj_label,
                }
            )
        return {"follows": follows, "notices": notices}

    return store._read("list_task_follows", _run)


def upsert_task_board_follow(
    store: TaskBoardStore,
    owner: str,
    scope_kind: str,
    scope_id: str,
    *,
    keep_until_new: bool = False,
    now: float | None = None,
    project_owner: str | None = None,
    include_unowned_projects: bool = False,
) -> dict[str, Any]:
    """Create or update a follow and clear any matching pending auto-unfollow notice."""
    project_key, _ = parse_follow_scope_id(scope_kind, scope_id)
    timestamp = float(now) if now is not None else datetime.now(UTC).timestamp()

    def _write(session: Session) -> dict[str, Any]:
        store._lock_owner(session, owner)
        ws = current_workspace_id()
        row = session.get(SqlTaskBoardFollow, (ws, owner, scope_kind, scope_id))
        if row is None:
            count = (
                session.scalar(
                    select(func.count())
                    .select_from(SqlTaskBoardFollow)
                    .where(*store._scope(SqlTaskBoardFollow, owner))
                )
                or 0
            )
            if count >= store.limits.max_follows:
                raise ReportError("follow_limit", "", "Follow limit reached", status=409)
            row = SqlTaskBoardFollow(
                workspace_id=ws,
                owner_id=owner,
                scope_kind=scope_kind,
                scope_id=scope_id,
                created_at=timestamp,
                keep_until_new=bool(keep_until_new),
            )
            session.add(row)
        else:
            row.keep_until_new = bool(keep_until_new)

        # Following or undoing consumes any pending auto-unfollow notice via indexed PK range.
        _delete_scope_follow_notices(
            session,
            ws=ws,
            owner=owner,
            scope_kind=scope_kind,
            scope_id=scope_id,
            check_legacy_window=True,
        )

        project_names, source_names = _resolve_scope_labels(
            session,
            store,
            owner,
            [project_key],
            project_owner=project_owner,
            include_unowned_projects=include_unowned_projects,
        )
        return _serialize_follow(row, project_names, source_names)

    return run_write_transaction(store._writes, "upsert_task_follow", _write)


def delete_task_board_follow(
    store: TaskBoardStore,
    owner: str,
    scope_kind: str,
    scope_id: str,
) -> bool:
    """Delete a follow row by primary key (idempotent)."""
    parse_follow_scope_id(scope_kind, scope_id)

    def _write(session: Session) -> bool:
        store._lock_owner(session, owner)
        ws = current_workspace_id()
        row = session.get(SqlTaskBoardFollow, (ws, owner, scope_kind, scope_id))
        if row is None:
            return False
        session.delete(row)
        return True

    return run_write_transaction(store._writes, "delete_task_follow", _write)


def dismiss_task_board_follow_notice(
    store: TaskBoardStore,
    owner: str,
    event_id: str,
) -> bool:
    """Acknowledge and delete a one-shot auto-unfollow notice by primary key."""
    if not isinstance(event_id, str) or not event_id or len(event_id) > 128:
        raise ReportError("bad_value", "notice_id", "Invalid notice id")

    def _write(session: Session) -> bool:
        store._lock_owner(session, owner)
        ws = current_workspace_id()
        row = session.get(SqlTaskBoardAttentionEvent, (ws, owner, FOLLOW_NOTICE_REF, event_id))
        if row is None or row.kind != FOLLOW_NOTICE_KIND:
            return False
        session.delete(row)
        return True

    return run_write_transaction(store._writes, "dismiss_task_follow_notice", _write)
