"""Documents index: the files each task reports, by project, series and host.

A file row is a pure function of its item (:func:`item_file_rows`) and exists only while the
item's source is visible. Writers call :func:`sync_item_files` with the items they changed in
the owner-locked transaction; it rewrites only items whose rows differ and moves their whole
contribution between counter buckets. Reads never scan more than one bounded window.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, delete, func, insert, or_, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlConversationMetadata,
    SqlHost,
    SqlProject,
    SqlProjectHostBinding,
    SqlProjectHostEntry,
    SqlTaskBoardFile,
    SqlTaskBoardFileCount,
    SqlTaskBoardFileSeriesCount,
    SqlTaskBoardItem,
    SqlTaskBoardItemWorkLabel,
    SqlTaskBoardScopeCount,
    SqlTaskBoardSource,
    current_workspace_id,
)
from omnigent.server.task_board.models import OPEN_PROGRESS, ReportError, utc_text, utc_timestamp

if TYPE_CHECKING:
    from omnigent.stores.task_board_store import TaskBoardStore

MAX_ITEM_FILES = 200
FILE_WINDOW = 2000
TASK_PAGE = 50
TODAY_ROWS = 6
KINDS = ("html", "md", "image", "pdf", "other")
_KIND_BY_EXT = {
    "html": "html",
    "htm": "html",
    "md": "md",
    "markdown": "md",
    "png": "image",
    "jpg": "image",
    "jpeg": "image",
    "gif": "image",
    "webp": "image",
    "svg": "image",
    "bmp": "image",
    "avif": "image",
    "pdf": "pdf",
}
_PATH_ROW_ID = re.compile(r"^path(?:[._-]|$)")
_BLANK_VALUES = {"", "-", "—"}
_ITEM_CHUNK = 250
_MAX_SIZE = 2**53 - 1
# Overview's "today" starts at the caller's local midnight, never more than this far back.
TODAY_MAX_SECONDS = 2 * 86400


@dataclass(frozen=True)
class FileRow:
    """One indexed file of one task; field order is the stored column order."""

    file_id: str
    source_id: str
    uid: str
    project_key: str
    group_id: str
    is_open: bool
    ord: int
    host: str
    path: str
    name: str
    ext: str
    kind: str
    size: int | None
    modified: float
    old: bool
    version: str | None


_ROW_FIELDS = tuple(FileRow.__dataclass_fields__)


def file_kind(ext: str) -> str:
    """Map an extension (no dot, any case) to html / md / image / pdf / other."""
    return _KIND_BY_EXT.get(ext.lower(), "other")


def _file_id(source_id: str, uid: str, host: str, path: str) -> str:
    return hashlib.sha256("\0".join((source_id, uid, host, path)).encode()).hexdigest()[:32]


def _base_name(path: str) -> str:
    return re.split(r"[\\/]", path)[-1] or path


def _extension(name: str) -> str:
    match = re.search(r"\.([A-Za-z0-9]+)$", name)
    return match.group(1).lower()[:16] if match else ""


def _holder_host(body: Mapping[str, Any]) -> str:
    spans = body.get("omnigent.ai:workedBy")
    best: tuple[str, str] | None = None
    for span in spans if isinstance(spans, list) else []:
        if not isinstance(span, Mapping):
            continue
        host, start = span.get("host"), span.get("from")
        if isinstance(host, str) and host.strip():
            key = (start if isinstance(start, str) else "", host.strip()[:128])
            if best is None or key[0] >= best[0]:
                best = key
    return best[1] if best else ""


def _time(value: Any, fallback: float) -> float:
    if isinstance(value, str):
        try:
            return utc_timestamp(value)
        except ValueError:
            return fallback
    return fallback


def _reported_files(body: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """The full file list (``omnigent.ai:files``) when the source sends one."""
    raw = body.get("omnigent.ai:files")
    if not isinstance(raw, list):
        return None
    files: list[dict[str, Any]] = []
    for entry in raw[:MAX_ITEM_FILES]:
        if not isinstance(entry, Mapping):
            continue
        path = entry.get("path")
        if not isinstance(path, str) or not path.strip():
            continue
        size = entry.get("size")
        files.append(
            {
                "path": path,
                "name": entry.get("name") if isinstance(entry.get("name"), str) else None,
                "host": entry.get("host") if isinstance(entry.get("host"), str) else None,
                "modified": entry.get("modified"),
                "size": size if type(size) is int and 0 <= size <= _MAX_SIZE else None,
                "old": False,
                "version": None,
            }
        )
    return files


def _display_files(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    """File rows of the task's card display, the way the card itself lists them."""
    display = body.get("omnigent.ai:sourceDisplay")
    rows = display.get("rows") if isinstance(display, Mapping) else None
    files: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        meta = row.get("file")
        row_id = row.get("id")
        is_file = isinstance(meta, Mapping) or (
            isinstance(row_id, str) and _PATH_ROW_ID.match(row_id) is not None
        )
        value = row.get("value")
        if not is_file or not isinstance(value, str) or value.strip() in _BLANK_VALUES:
            continue
        meta = meta if isinstance(meta, Mapping) else {}
        files.append(
            {
                "path": value,
                "name": meta.get("name") if isinstance(meta.get("name"), str) else None,
                "host": meta.get("host") if isinstance(meta.get("host"), str) else None,
                "modified": meta.get("modified"),
                "size": None,
                "old": meta.get("archived") is True,
                "version": meta.get("versionLabel")
                if isinstance(meta.get("versionLabel"), str)
                else None,
            }
        )
    return files


def item_file_rows(
    *,
    source_id: str,
    uid: str,
    body: Mapping[str, Any],
    project_key: str,
    group_id: str,
    progress: str,
    gone: bool,
    source_updated: float,
) -> list[FileRow]:
    """Derive an item's file rows: its full file list when sent, else its card's file rows."""
    reported = _reported_files(body)
    entries = reported if reported is not None else _display_files(body)
    fallback_host = _holder_host(body)
    is_open = progress in OPEN_PROGRESS and not gone
    seen: set[tuple[str, str]] = set()
    rows: list[FileRow] = []
    for entry in entries:
        path = entry["path"][:2048]
        host = (entry["host"] or "").strip()[:128] or fallback_host
        if (host, path) in seen:
            continue
        seen.add((host, path))
        name = (entry["name"] or _base_name(path))[:255]
        ext = _extension(name) or _extension(_base_name(path))
        rows.append(
            FileRow(
                file_id=_file_id(source_id, uid, host, path),
                source_id=source_id,
                uid=uid,
                project_key=project_key,
                group_id=group_id,
                is_open=is_open,
                ord=len(rows),
                host=host,
                path=path,
                name=name,
                ext=ext,
                kind=file_kind(ext),
                size=entry["size"],
                modified=_time(entry["modified"], source_updated),
                old=bool(entry["old"]),
                version=(entry["version"] or "")[:128] or None,
            )
        )
        if len(rows) >= MAX_ITEM_FILES:
            break
    return rows


def rows_for_item(item: SqlTaskBoardItem) -> list[FileRow]:
    return item_file_rows(
        source_id=item.source_id,
        uid=item.uid,
        body=item.body or {},
        project_key=item.project_key or "",
        group_id=item.group_id or "",
        progress=item.progress,
        gone=item.gone_at is not None,
        source_updated=item.source_updated,
    )


class _Deltas:
    """Coalesced counter moves of one sync; a bucket reaching 0 is deleted."""

    def __init__(self) -> None:
        self.hosts: dict[tuple[str, str], int] = {}
        self.series: dict[tuple[str, str], list[int]] = {}

    def add(self, rows: Iterable[tuple[str, str, str]], sign: int) -> None:
        """``rows`` = (project_key, group_id, host) per file of ONE item."""
        rows = list(rows)
        if not rows:
            return
        buckets: set[tuple[str, str]] = set()
        for project_key, group_id, host in rows:
            key = (project_key, host)
            self.hosts[key] = self.hosts.get(key, 0) + sign
            bucket = self.series.setdefault((project_key, group_id), [0, 0])
            bucket[0] += sign
            buckets.add((project_key, group_id))
        for key in buckets:
            self.series[key][1] += sign

    def apply(self, session: Session, owner: str) -> None:
        ws = current_workspace_id()
        for (project_key, host), delta in self.hosts.items():
            if not delta:
                continue
            row = session.get(SqlTaskBoardFileCount, (ws, owner, project_key, host))
            files_n = (row.files_n if row is not None else 0) + delta
            if files_n <= 0:
                if row is not None:
                    session.delete(row)
            elif row is None:
                session.add(
                    SqlTaskBoardFileCount(
                        workspace_id=ws,
                        owner_id=owner,
                        project_key=project_key,
                        host=host,
                        files_n=files_n,
                    )
                )
            else:
                row.files_n = files_n
        for (project_key, group_id), (files_delta, tasks_delta) in self.series.items():
            if not files_delta and not tasks_delta:
                continue
            row = session.get(SqlTaskBoardFileSeriesCount, (ws, owner, project_key, group_id))
            files_n = (row.files_n if row is not None else 0) + files_delta
            tasks_n = (row.tasks_n if row is not None else 0) + tasks_delta
            if files_n <= 0:
                if row is not None:
                    session.delete(row)
            elif row is None:
                session.add(
                    SqlTaskBoardFileSeriesCount(
                        workspace_id=ws,
                        owner_id=owner,
                        project_key=project_key,
                        group_id=group_id,
                        files_n=files_n,
                        tasks_n=max(0, tasks_n),
                    )
                )
            else:
                row.files_n = files_n
                row.tasks_n = max(0, tasks_n)


def _scope(model: Any, owner: str) -> tuple[Any, ...]:
    return (model.workspace_id == current_workspace_id(), model.owner_id == owner)


def _row_values(row: FileRow, owner: str) -> dict[str, Any]:
    values = {field: getattr(row, field) for field in _ROW_FIELDS}
    values.update(workspace_id=current_workspace_id(), owner_id=owner)
    return values


def sync_item_files(session: Session, owner: str, items: Iterable[SqlTaskBoardItem]) -> None:
    """Make the stored rows of ``items`` (all of a visible source) equal their derivation."""
    by_source: dict[str, dict[str, SqlTaskBoardItem]] = {}
    for item in items:
        by_source.setdefault(item.source_id, {})[item.uid] = item
    deltas = _Deltas()
    for source_id, wanted in by_source.items():
        uids = sorted(wanted)
        for offset in range(0, len(uids), _ITEM_CHUNK):
            chunk = uids[offset : offset + _ITEM_CHUNK]
            stored: dict[str, list[FileRow]] = {}
            for record in session.execute(
                select(*(getattr(SqlTaskBoardFile, field) for field in _ROW_FIELDS)).where(
                    *_scope(SqlTaskBoardFile, owner),
                    SqlTaskBoardFile.source_id == source_id,
                    SqlTaskBoardFile.uid.in_(chunk),
                )
            ):
                stored.setdefault(record.uid, []).append(_stored_row(record))
            changed: list[str] = []
            inserts: list[dict[str, Any]] = []
            for uid in chunk:
                desired = rows_for_item(wanted[uid])
                old = sorted(stored.get(uid, []), key=lambda row: row.ord)
                if old == desired:
                    continue
                if old:
                    changed.append(uid)
                deltas.add(((row.project_key, row.group_id, row.host) for row in old), -1)
                deltas.add(((row.project_key, row.group_id, row.host) for row in desired), 1)
                inserts.extend(_row_values(row, owner) for row in desired)
            if changed:
                session.execute(
                    delete(SqlTaskBoardFile).where(
                        *_scope(SqlTaskBoardFile, owner),
                        SqlTaskBoardFile.source_id == source_id,
                        SqlTaskBoardFile.uid.in_(changed),
                    )
                )
            if inserts:
                session.execute(insert(SqlTaskBoardFile), inserts)
    deltas.apply(session, owner)


def _stored_row(record: Any) -> FileRow:
    values = dict(zip(_ROW_FIELDS, record, strict=True))
    values.update(
        is_open=bool(values["is_open"]),
        old=bool(values["old"]),
        modified=float(values["modified"]),
        size=None if values["size"] is None else int(values["size"]),
    )
    return FileRow(**values)


def sync_source_files(session: Session, owner: str, source_id: str) -> None:
    """Index every item of a source that just became visible (gone items included)."""
    last_uid: str | None = None
    while True:
        stmt = (
            select(SqlTaskBoardItem)
            .where(*_scope(SqlTaskBoardItem, owner), SqlTaskBoardItem.source_id == source_id)
            .order_by(SqlTaskBoardItem.uid)
            .limit(500)
        )
        if last_uid is not None:
            stmt = stmt.where(SqlTaskBoardItem.uid > last_uid)
        batch = list(session.scalars(stmt))
        if not batch:
            return
        sync_item_files(session, owner, batch)
        last_uid = batch[-1].uid


def remove_source_files(session: Session, owner: str, source_id: str) -> None:
    """Drop a source's rows (hidden or deleted) and debit their contribution in bulk."""
    deltas = _Deltas()
    per_item: dict[str, list[tuple[str, str, str]]] = {}
    for uid, project_key, group_id, host in session.execute(
        select(
            SqlTaskBoardFile.uid,
            SqlTaskBoardFile.project_key,
            SqlTaskBoardFile.group_id,
            SqlTaskBoardFile.host,
        ).where(*_scope(SqlTaskBoardFile, owner), SqlTaskBoardFile.source_id == source_id)
    ):
        per_item.setdefault(uid, []).append((project_key, group_id, host))
    if not per_item:
        return
    for rows in per_item.values():
        deltas.add(rows, -1)
    session.execute(
        delete(SqlTaskBoardFile).where(
            *_scope(SqlTaskBoardFile, owner), SqlTaskBoardFile.source_id == source_id
        )
    )
    deltas.apply(session, owner)


# ---------------------------------------------------------------- reads


@dataclass(frozen=True)
class FileFilters:
    """Name / suffix / kind / time filters shared by the task list and the expanded task."""

    text: str | None = None
    suffix: str | None = None
    kind: str | None = None
    since: float | None = None

    def matches(self, name: str, ext: str, kind: str) -> bool:
        lower = name.lower()
        if self.text and self.text.strip().lower() not in lower:
            return False
        if self.kind and self.kind != "all" and kind != self.kind:
            return False
        tokens = (self.suffix or "").lower().split()
        if tokens and not any(_suffix_match(token, lower, ext) for token in tokens):
            return False
        return True


def _suffix_match(token: str, name: str, ext: str) -> bool:
    """``html`` = extension, ``_design.md`` = name ending, ``*`` / ``?`` = glob."""
    if "*" in token or "?" in token:
        return fnmatch.fnmatchcase(name, token)
    stripped = token.lstrip(".")
    if stripped.isalnum():
        return ext == stripped
    return name.endswith(token)


@dataclass(frozen=True)
class FileTaskQuery:
    scope: str = "all"
    project: str | None = None
    group: str | None = None
    closed: bool = False
    text: str | None = None
    suffix: str | None = None
    kind: str | None = None
    since: float | None = None
    focus_source: str | None = None
    focus_uid: str | None = None
    cursor: str | None = None
    limit: int = TASK_PAGE


@dataclass(frozen=True)
class FileListQuery:
    source_id: str
    uid: str
    within: str | None = None
    project: str | None = None
    group: str | None = None
    text: str | None = None
    suffix: str | None = None
    kind: str | None = None
    since: float | None = None
    order: str = "modified"


def _scope_filter(owner: str, scope: str, project: str | None, group: str | None) -> list[Any]:
    clauses: list[Any] = list(_scope(SqlTaskBoardFile, owner))
    if scope == "all":
        return clauses
    if project is None:
        raise ReportError("bad_value", "project", "This scope needs a project")
    clauses.append(SqlTaskBoardFile.project_key == project)
    if scope == "project":
        return clauses
    if scope != "series" or group is None:
        raise ReportError("bad_value", "scope", "Use all, project or series with a group")
    clauses.append(SqlTaskBoardFile.group_id == group)
    return clauses


def _newest_first() -> tuple[Any, Any]:
    return SqlTaskBoardFile.modified.desc(), SqlTaskBoardFile.file_id.desc()


def _item_pairs(pairs: list[tuple[str, str]]) -> Any:
    return or_(
        *(
            and_(SqlTaskBoardItem.source_id == source_id, SqlTaskBoardItem.uid == uid)
            for source_id, uid in pairs
        )
    )


def _read_items(session: Session, owner: str, pairs: list[tuple[str, str]]) -> dict[Any, Any]:
    found: dict[tuple[str, str], Any] = {}
    for offset in range(0, len(pairs), 100):
        chunk = pairs[offset : offset + 100]
        if not chunk:
            continue
        for row in session.execute(
            select(
                SqlTaskBoardItem.source_id,
                SqlTaskBoardItem.uid,
                SqlTaskBoardItem.body,
                SqlTaskBoardItem.gone_at,
                SqlTaskBoardItem.project_key,
                SqlTaskBoardItem.group_id,
            ).where(*_scope(SqlTaskBoardItem, owner), _item_pairs(chunk))
        ):
            found[(row.source_id, row.uid)] = row
    return found


def _group_name(body: Any) -> str | None:
    group = body.get("omnigent.ai:group") if isinstance(body, Mapping) else None
    if isinstance(group, Mapping):
        raw = group.get("name")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _project_names(
    session: Session,
    owner: str,
    keys: list[str],
    *,
    project_owner: str | None,
    include_unowned_projects: bool,
) -> dict[str, str | None]:
    from omnigent.server.task_board.overview import (
        _normalize_session_id,
        _resolve_project_names,
    )

    source_names: dict[str, str] = {}
    source_ids = [key.removeprefix("src:") for key in keys if key.startswith("src:")]
    if source_ids:
        for source_id, name in session.execute(
            select(SqlTaskBoardSource.source_id, SqlTaskBoardSource.name).where(
                *_scope(SqlTaskBoardSource, owner), SqlTaskBoardSource.source_id.in_(source_ids)
            )
        ):
            if name:
                source_names[source_id] = name
    resolved = _resolve_project_names(
        session,
        [key for key in keys if key and not key.startswith("src:")],
        project_owner=project_owner,
        include_unowned_projects=include_unowned_projects,
    )
    names: dict[str, str | None] = {}
    for key in keys:
        if not key:
            names[key] = None
        elif key.startswith("src:"):
            source_id = key.removeprefix("src:")
            names[key] = source_names.get(source_id) or source_id
        else:
            norm = _normalize_session_id(key)
            names[key] = resolved.get(key) or (resolved.get(norm) if norm else None) or key
    return names


def read_files_tree(
    store: TaskBoardStore,
    owner: str,
    *,
    project: str | None = None,
    project_owner: str | None = None,
    include_unowned_projects: bool = False,
) -> dict[str, Any]:
    """Projects (no ``project``) or the series of one project, from the counters."""

    def projects(session: Session) -> dict[str, Any]:
        grouped: dict[str, dict[str, int]] = {}
        for project_key, host, files_n in session.execute(
            select(
                SqlTaskBoardFileCount.project_key,
                SqlTaskBoardFileCount.host,
                SqlTaskBoardFileCount.files_n,
            ).where(*_scope(SqlTaskBoardFileCount, owner))
        ):
            if files_n > 0:
                grouped.setdefault(project_key, {})[host] = int(files_n)
        names = _project_names(
            session,
            owner,
            list(grouped),
            project_owner=project_owner,
            include_unowned_projects=include_unowned_projects,
        )
        out: list[dict[str, Any]] = []
        for project_key, hosts in grouped.items():
            last = session.scalar(
                select(func.max(SqlTaskBoardFile.modified)).where(
                    *_scope(SqlTaskBoardFile, owner), SqlTaskBoardFile.project_key == project_key
                )
            )
            out.append(
                {
                    "project": project_key,
                    "name": names.get(project_key),
                    "hosts": [
                        {"host": host, "n": n}
                        for host, n in sorted(hosts.items(), key=lambda kv: (-kv[1], kv[0]))
                        if host.strip()
                    ],
                    "n": sum(hosts.values()),
                    "last": utc_text(last) if last is not None else None,
                    "_last": last or 0.0,
                }
            )
        out.sort(key=lambda p: (-p["_last"], p["project"]))
        for entry in out:
            entry.pop("_last")
        return {"projects": out, "total": sum(p["n"] for p in out)}

    def series(session: Session, project_key: str) -> dict[str, Any]:
        rollup = list(
            session.execute(
                select(
                    SqlTaskBoardFileSeriesCount.group_id,
                    SqlTaskBoardFileSeriesCount.files_n,
                    SqlTaskBoardFileSeriesCount.tasks_n,
                ).where(
                    *_scope(SqlTaskBoardFileSeriesCount, owner),
                    SqlTaskBoardFileSeriesCount.project_key == project_key,
                )
            )
        )
        # A Result has keys(), so dict() needs its rows as a list of pairs.
        open_counts = dict(
            session.execute(
                select(SqlTaskBoardScopeCount.group_id, SqlTaskBoardScopeCount.open_n).where(
                    *_scope(SqlTaskBoardScopeCount, owner),
                    SqlTaskBoardScopeCount.project_key == project_key,
                )
            )
            .tuples()
            .all()
        )
        newest: dict[str, Any] = {}
        for group_id, _files_n, _tasks_n in rollup:
            newest[group_id] = session.execute(
                select(SqlTaskBoardFile.modified, SqlTaskBoardFile.source_id, SqlTaskBoardFile.uid)
                .where(
                    *_scope(SqlTaskBoardFile, owner),
                    SqlTaskBoardFile.project_key == project_key,
                    SqlTaskBoardFile.group_id == group_id,
                )
                .order_by(*_newest_first())
                .limit(1)
            ).first()
        items = _read_items(
            session,
            owner,
            sorted({(row.source_id, row.uid) for row in newest.values() if row is not None}),
        )
        out: list[dict[str, Any]] = []
        for group_id, files_n, tasks_n in rollup:
            if files_n <= 0:
                continue
            top = newest.get(group_id)
            item = items.get((top.source_id, top.uid)) if top is not None else None
            out.append(
                {
                    "group": group_id,
                    "name": _group_name(item.body) if item is not None else None,
                    "tasks": int(tasks_n),
                    "files": int(files_n),
                    "active": int(open_counts.get(group_id, 0) or 0) > 0,
                    "last": utc_text(top.modified) if top is not None else None,
                    "_last": top.modified if top is not None else 0.0,
                }
            )
        out.sort(key=lambda s: (not s["active"], -s["_last"], s["group"]))
        for entry in out:
            entry.pop("_last")
        name = _project_names(
            session,
            owner,
            [project_key],
            project_owner=project_owner,
            include_unowned_projects=include_unowned_projects,
        ).get(project_key)
        return {"project": project_key, "name": name, "series": out}

    def read(session: Session) -> dict[str, Any]:
        return projects(session) if project is None else series(session, project)

    return store._read("read_task_files_tree", read)


def _scope_total(session: Session, owner: str, query: FileTaskQuery) -> int:
    if query.scope == "series":
        row = session.get(
            SqlTaskBoardFileSeriesCount,
            (current_workspace_id(), owner, query.project, query.group),
        )
        return int(row.files_n) if row is not None else 0
    # No COALESCE: CockroachDB sums integers as DECIMAL and rejects an INT fallback.
    stmt = select(func.sum(SqlTaskBoardFileCount.files_n)).where(
        *_scope(SqlTaskBoardFileCount, owner)
    )
    if query.scope == "project":
        stmt = stmt.where(SqlTaskBoardFileCount.project_key == query.project)
    return int(session.scalar(stmt) or 0)


def _window_rows(
    session: Session, clauses: list[Any], since: float | None, columns: Iterable[Any]
) -> list[Any]:
    stmt = select(*columns).where(*clauses)
    if since is not None:
        stmt = stmt.where(SqlTaskBoardFile.modified >= since)
    return list(session.execute(stmt.order_by(*_newest_first()).limit(FILE_WINDOW + 1)))


def read_file_tasks(store: TaskBoardStore, owner: str, query: FileTaskQuery) -> dict[str, Any]:
    """Tasks of a scope with files matching the filters, newest matching file first.

    Reads only the newest ``FILE_WINDOW + 1`` rows of the scope; ``matched`` counts the open
    branch and ``closed_matched`` the closed one, both over the whole window.
    """
    from omnigent.stores.task_board_store import _next_cursor, _read_cursor

    clauses = _scope_filter(owner, query.scope, query.project, query.group)
    filters = FileFilters(query.text, query.suffix, query.kind, query.since)
    fingerprint, cursor = _read_cursor(owner, "file_tasks", query, position_length=3)
    after: tuple[float, str, str] | None = None
    if cursor:
        try:
            last = float(cursor["position"][0])
            if not math.isfinite(last):
                raise ValueError
        except ValueError:
            raise ReportError("bad_value", "cursor", "Invalid cursor for this query") from None
        after = (last, cursor["position"][1], cursor["position"][2])
    focus = (
        (query.focus_source, query.focus_uid)
        if query.focus_source is not None and query.focus_uid is not None
        else None
    )

    def read(session: Session) -> dict[str, Any]:
        window = _window_rows(
            session,
            clauses,
            query.since,
            (
                SqlTaskBoardFile.source_id,
                SqlTaskBoardFile.uid,
                SqlTaskBoardFile.name,
                SqlTaskBoardFile.ext,
                SqlTaskBoardFile.kind,
                SqlTaskBoardFile.modified,
                SqlTaskBoardFile.is_open,
                SqlTaskBoardFile.file_id,
            ),
        )
        capped = len(window) > FILE_WINDOW
        # Every field the filters and grouping read, JSON-encoded so no separator is ambiguous.
        window_digest = hashlib.sha256(
            json.dumps([list(row) for row in window[:FILE_WINDOW]]).encode()
        ).hexdigest()[:16]
        if cursor and cursor.get("window") != window_digest:
            raise ReportError(
                "stale_cursor", "cursor", "The list changed; start from the first page", status=409
            )
        tasks: dict[tuple[str, str], dict[str, Any]] = {}
        for row in window[:FILE_WINDOW]:
            if not filters.matches(row.name, row.ext, row.kind):
                continue
            entry = tasks.setdefault(
                (row.source_id, row.uid),
                {"n": 0, "last": float(row.modified), "open": bool(row.is_open)},
            )
            entry["n"] += 1
        totals = {True: {"tasks": 0, "files": 0}, False: {"tasks": 0, "files": 0}}
        for entry in tasks.values():
            totals[entry["open"]]["tasks"] += 1
            totals[entry["open"]]["files"] += entry["n"]
        branch = sorted(
            (
                (entry["last"], key[0], key[1])
                for key, entry in tasks.items()
                if entry["open"] is (not query.closed) and key != focus
            ),
            key=lambda t: (-t[0], t[1], t[2]),
        )
        if after is not None:
            branch = [
                t for t in branch if t[0] < after[0] or (t[0] == after[0] and t[1:] > after[1:])
            ]
        page = branch[: query.limit]
        more = len(branch) > query.limit
        focused: dict[str, Any] | None = None
        if focus is not None and after is None:
            if focus in tasks and tasks[focus]["open"] is (not query.closed):
                entry = tasks[focus]
                focused = {"n": entry["n"], "last": entry["last"], "outside_window": False}
            else:
                focused = _focus_outside(session, clauses, focus, filters, query.closed)
        refs = ([focus] if focused is not None and focus is not None else []) + [
            (t[1], t[2]) for t in page
        ]
        items = _read_items(session, owner, refs)
        out: list[dict[str, Any]] = []
        if focused is not None and focus is not None:
            out.append(_task_entry(focus, items.get(focus), focused, not query.closed))
        for _last, source_id, uid in page:
            ref = (source_id, uid)
            out.append(_task_entry(ref, items.get(ref), tasks[ref], not query.closed))
        next_cursor = None
        if more and page:
            last, source_id, uid = page[-1]
            next_cursor = _next_cursor(
                fingerprint, (repr(last), source_id, uid), window=window_digest
            )
        return {
            "tasks": out,
            "next_cursor": next_cursor,
            "capped": capped,
            "matched": totals[True],
            "closed_matched": totals[False],
            "scope_files": _scope_total(session, owner, query),
        }

    return store._read("read_task_files_tasks", read)


def _focus_outside(
    session: Session,
    clauses: list[Any],
    focus: tuple[str, str],
    filters: FileFilters,
    closed: bool,
) -> dict[str, Any] | None:
    rows = list(
        session.execute(
            select(
                SqlTaskBoardFile.name,
                SqlTaskBoardFile.ext,
                SqlTaskBoardFile.kind,
                SqlTaskBoardFile.modified,
                SqlTaskBoardFile.is_open,
            ).where(
                *clauses,
                SqlTaskBoardFile.source_id == focus[0],
                SqlTaskBoardFile.uid == focus[1],
            )
        )
    )
    if not rows or bool(rows[0].is_open) is closed:
        return None
    matching = [
        row
        for row in rows
        if (filters.since is None or row.modified >= filters.since)
        and filters.matches(row.name, row.ext, row.kind)
    ]
    newest = max(float(row.modified) for row in (matching or rows))
    return {"n": len(matching), "last": newest, "outside_window": True}


def _task_entry(
    ref: tuple[str, str], item: Any, stats: Mapping[str, Any], is_open: bool
) -> dict[str, Any]:
    body = item.body if item is not None and isinstance(item.body, Mapping) else {}
    key = body.get("omnigent.ai:key")
    entry = {
        "source_id": ref[0],
        "uid": ref[1],
        "key": key if isinstance(key, str) else None,
        "title": body.get("title") if isinstance(body.get("title"), str) else None,
        "project_key": item.project_key if item is not None else None,
        "group_id": item.group_id if item is not None else None,
        "closed": not is_open,
        "archived": item is not None and item.gone_at is not None,
        "n": int(stats["n"]),
        "last": utc_text(float(stats["last"])),
    }
    if stats.get("outside_window"):
        entry["outside_window"] = True
    return entry


_ABS_OR_TILDE_RE = re.compile(r"^(?:[A-Za-z]:|/|\\|~(?:[/\\]|$))")
_WIN_PATH_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|\\\\)")


def _safe_relative_parts(path: str) -> list[str] | None:
    stripped = path.strip()
    if (
        not stripped
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped)
        or _ABS_OR_TILDE_RE.match(stripped)
    ):
        return None
    raw_parts = re.split(r"[\\/]+", stripped)
    if ".." in raw_parts:
        return None
    parts = [part for part in raw_parts if part and part != "."]
    return parts or None


def _join_host_path(workspace: str, parts: list[str]) -> str:
    if _WIN_PATH_RE.match(workspace):
        base = workspace.rstrip("\\/")
        return f"{base}\\{'\\'.join(parts)}"
    base = "/" if workspace == "/" else workspace.rstrip("/")
    tail = "/".join(parts)
    return f"/{tail}" if base == "/" else f"{base}/{tail}"


def _extract_worked_candidates(
    items: Mapping[tuple[str, str], Any],
    unresolved_cf: set[str],
    normalize_id: Any,
    *,
    priority: int,
) -> list[tuple[int, str, str, str]]:
    candidates: list[tuple[int, str, str, str]] = []
    for item in items.values():
        body = item.body if item is not None and isinstance(item.body, Mapping) else None
        spans = body.get("omnigent.ai:workedBy") if body is not None else None
        if not isinstance(spans, list):
            continue
        for span in spans:
            if not isinstance(span, Mapping):
                continue
            span_host, span_sid = span.get("host"), span.get("session")
            if not (isinstance(span_host, str) and isinstance(span_sid, str)):
                continue
            span_cf = span_host.strip().casefold()
            norm_sid = normalize_id(span_sid) if span_cf in unresolved_cf else None
            if norm_sid is None:
                continue
            span_from = span.get("from")
            candidates.append(
                (priority, span_from if isinstance(span_from, str) else "", span_cf, norm_sid)
            )
    return candidates


def _resolve_conv_hosts(
    session: Session,
    ws: int,
    candidates: list[tuple[int, str, str, str]],
    owned_host_ids: set[str],
) -> dict[str, str]:
    if not candidates:
        return {}
    candidate_sids = list(dict.fromkeys(c[3] for c in candidates))[:64]
    conv_hosts = {
        str(cid): str(hid)
        for cid, hid in session.execute(
            select(SqlConversationMetadata.id, SqlConversationMetadata.host_id).where(
                SqlConversationMetadata.workspace_id == ws,
                SqlConversationMetadata.id.in_(candidate_sids),
                SqlConversationMetadata.host_id.is_not(None),
            )
        )
        if hid and str(hid) in owned_host_ids
    }
    if not conv_hosts:
        return {}
    resolved_cf: dict[str, str] = {}
    for _priority, _from, span_cf, norm_sid in sorted(
        candidates, key=lambda c: (c[0], c[1]), reverse=True
    ):
        if span_cf not in resolved_cf and norm_sid in conv_hosts:
            resolved_cf[span_cf] = conv_hosts[norm_sid]
    return resolved_cf


def _resolve_host_ids_via_worked_by(
    session: Session,
    owner: str,
    ws: int,
    unresolved: list[str],
    task_refs: list[tuple[str, str]],
    owned_host_ids: set[str],
    normalize_id: Any,
) -> dict[str, str]:
    unresolved_cf = {label.casefold() for label in unresolved}
    direct_items = _read_items(session, owner, task_refs)
    resolved_cf = _resolve_conv_hosts(
        session,
        ws,
        _extract_worked_candidates(direct_items, unresolved_cf, normalize_id, priority=1),
        owned_host_ids,
    )
    remaining_labels = [label for label in unresolved if label.casefold() not in resolved_cf]
    if remaining_labels:
        task_ref_set = set(task_refs)
        seen_label_cf: set[str] = set()
        for label in remaining_labels:
            label_cf = label.casefold()
            if label_cf in seen_label_cf:
                continue
            seen_label_cf.add(label_cf)
            variants = sorted(
                {v for v in (label, label.lower(), label.upper(), label.title()) if v}
            )
            matched_refs = [
                (str(src), str(uid))
                for src, uid in session.execute(
                    select(SqlTaskBoardItemWorkLabel.source_id, SqlTaskBoardItemWorkLabel.uid)
                    .where(
                        *_scope(SqlTaskBoardItemWorkLabel, owner),
                        SqlTaskBoardItemWorkLabel.kind == "host",
                        SqlTaskBoardItemWorkLabel.value.in_(variants),
                    )
                    .limit(16)
                )
                if (str(src), str(uid)) not in task_ref_set
            ]
            if matched_refs:
                indexed_items = _read_items(session, owner, matched_refs)
                resolved_cf.update(
                    _resolve_conv_hosts(
                        session,
                        ws,
                        _extract_worked_candidates(
                            indexed_items, {label_cf}, normalize_id, priority=0
                        ),
                        owned_host_ids,
                    )
                )
            if label_cf in resolved_cf:
                continue
            ci_refs = [
                (str(src), str(uid))
                for src, uid in session.execute(
                    select(SqlTaskBoardItemWorkLabel.source_id, SqlTaskBoardItemWorkLabel.uid)
                    .where(
                        *_scope(SqlTaskBoardItemWorkLabel, owner),
                        SqlTaskBoardItemWorkLabel.kind == "host",
                        func.lower(SqlTaskBoardItemWorkLabel.value) == label.lower(),
                    )
                    .limit(16)
                )
                if (str(src), str(uid)) not in task_ref_set
            ]
            if ci_refs:
                ci_items = _read_items(session, owner, ci_refs)
                resolved_cf.update(
                    _resolve_conv_hosts(
                        session,
                        ws,
                        _extract_worked_candidates(ci_items, {label_cf}, normalize_id, priority=0),
                        owned_host_ids,
                    )
                )
    return {label: hid for label in unresolved if (hid := resolved_cf.get(label.casefold()))}


def _resolve_project_workspaces(
    session: Session,
    ws: int,
    project_host_pairs: set[tuple[str, str]],
    *,
    project_owner: str | None,
    include_unowned_projects: bool,
) -> dict[tuple[str, str], str]:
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

    candidate_proj_ids = sorted({proj_id for proj_id, _ in project_host_pairs})
    verified_proj_ids = {
        str(pid)
        for pid in session.scalars(
            select(SqlProject.id).where(
                SqlProject.workspace_id == ws,
                SqlProject.id.in_(candidate_proj_ids),
                owner_filter,
            )
        )
    }
    if not verified_proj_ids:
        return {}

    verified_pairs = {(pid, hid) for pid, hid in project_host_pairs if pid in verified_proj_ids}
    needed_host_ids = sorted({hid for _, hid in verified_pairs})
    workspaces: dict[tuple[str, str], str] = {}
    for pid, hid, workspace in session.execute(
        select(
            SqlProjectHostEntry.project_id,
            SqlProjectHostEntry.host_id,
            SqlProjectHostEntry.workspace,
        ).where(
            SqlProjectHostEntry.workspace_id == ws,
            SqlProjectHostEntry.project_id.in_(sorted(verified_proj_ids)),
            SqlProjectHostEntry.host_id.in_(needed_host_ids),
        )
    ):
        if workspace:
            workspaces[(str(pid), str(hid))] = str(workspace)

    missing_pairs = verified_pairs - set(workspaces)
    if missing_pairs:
        for pid, hid, workspace in session.execute(
            select(
                SqlProjectHostBinding.project_id,
                SqlProjectHostBinding.host_id,
                SqlProjectHostBinding.workspace,
            )
            .where(
                SqlProjectHostBinding.workspace_id == ws,
                SqlProjectHostBinding.project_id.in_(sorted({p for p, _ in missing_pairs})),
                SqlProjectHostBinding.host_id.in_(sorted({h for _, h in missing_pairs})),
                SqlProjectHostBinding.enabled.is_(True),
            )
            .order_by(
                SqlProjectHostBinding.is_primary.desc(),
                SqlProjectHostBinding.created_at.asc(),
            )
        ):
            if workspace:
                workspaces.setdefault((str(pid), str(hid)), str(workspace))
    return workspaces


def _resolve_file_hosts_and_paths(
    session: Session,
    owner: str,
    rows: list[Any],
    *,
    project_owner: str | None,
    include_unowned_projects: bool,
) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Resolve feed host labels to ``host_id`` and relative file paths to ``host_path``."""
    host_labels = sorted({row.host.strip() for row in rows if row.host and row.host.strip()})
    if not host_labels:
        return {}, {}

    from omnigent.server.task_board.overview import _normalize_session_id

    ws = current_workspace_id()
    host_rows = list(
        session.execute(
            select(SqlHost.host_id, SqlHost.name)
            .where(
                SqlHost.workspace_id == ws,
                SqlHost.user_id == owner,
                SqlHost.deleted_at.is_(None),
            )
            .order_by(SqlHost.updated_at.desc())
        )
    )
    if not host_rows:
        return {}, {}

    by_id: dict[str, str] = {}
    by_name: dict[str, str] = {}
    by_name_cf: dict[str, str] = {}
    owned_host_ids: set[str] = set()
    for host_id, name in host_rows:
        hid = str(host_id)
        owned_host_ids.add(hid)
        by_id[hid] = hid
        if norm := _normalize_session_id(hid):
            by_id.setdefault(norm, hid)
        if name:
            by_name.setdefault(name, hid)
            by_name_cf.setdefault(name.strip().casefold(), hid)

    host_id_by_label: dict[str, str] = {}
    unresolved: list[str] = []
    for label in host_labels:
        norm_label = _normalize_session_id(label)
        matched = (
            by_id.get(label)
            or (by_id.get(norm_label) if norm_label else None)
            or by_name.get(label)
            or by_name_cf.get(label.casefold())
        )
        if matched:
            host_id_by_label[label] = matched
        else:
            unresolved.append(label)

    if unresolved:
        task_refs = list(dict.fromkeys((row.source_id, row.uid) for row in rows))
        host_id_by_label.update(
            _resolve_host_ids_via_worked_by(
                session,
                owner,
                ws,
                unresolved,
                task_refs,
                owned_host_ids,
                _normalize_session_id,
            )
        )

    rel_parts_by_row: dict[str, list[str]] = {}
    project_host_pairs: set[tuple[str, str]] = set()
    raw_to_norm_project: dict[str, str] = {}
    for row in rows:
        label = row.host.strip() if row.host else ""
        hid = host_id_by_label.get(label)
        parts = _safe_relative_parts(row.path) if (hid and row.project_key) else None
        norm_proj = _normalize_session_id(row.project_key) if parts is not None else None
        if not (hid and parts and norm_proj):
            continue
        raw_to_norm_project[row.project_key] = norm_proj
        rel_parts_by_row[row.file_id] = parts
        project_host_pairs.add((norm_proj, hid))

    if not project_host_pairs:
        return host_id_by_label, {}

    workspaces = _resolve_project_workspaces(
        session,
        ws,
        project_host_pairs,
        project_owner=project_owner,
        include_unowned_projects=include_unowned_projects,
    )
    if not workspaces:
        return host_id_by_label, {}

    host_paths_by_key: dict[tuple[str, str], str] = {}
    for row in rows:
        parts = rel_parts_by_row.get(row.file_id)
        label = row.host.strip() if row.host else ""
        hid = host_id_by_label.get(label)
        norm_proj = raw_to_norm_project.get(row.project_key)
        workspace = workspaces.get((norm_proj, hid)) if (parts and hid and norm_proj) else None
        if (
            workspace
            and parts
            and hid
            and not (_WIN_PATH_RE.match(workspace) and any(":" in part for part in parts))
        ):
            host_paths_by_key[(row.file_id, hid)] = _join_host_path(workspace, parts)

    return host_id_by_label, host_paths_by_key


def _file_entry(
    row: Any,
    *,
    host_id: str | None = None,
    host_path: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": row.file_id,
        "source_id": row.source_id,
        "uid": row.uid,
        "project_key": row.project_key,
        "group_id": row.group_id,
        "host": row.host or None,
        "name": row.name,
        "path": row.path,
        "ext": row.ext,
        "kind": row.kind,
        "size": row.size,
        "modified": utc_text(float(row.modified)),
        "old": bool(row.old),
        "version": row.version,
    }
    if host_id is not None:
        entry["host_id"] = host_id
    if host_path is not None:
        entry["host_path"] = host_path
    return entry


def read_task_files(
    store: TaskBoardStore,
    owner: str,
    query: FileListQuery,
    *,
    project_owner: str | None = None,
    include_unowned_projects: bool = False,
) -> dict[str, Any]:
    """One task's files under the filters; ``within`` keeps only those in that scope's window."""
    filters = FileFilters(query.text, query.suffix, query.kind, query.since)
    window_clauses = (
        _scope_filter(owner, query.within, query.project, query.group)
        if query.within is not None
        else None
    )

    def read(session: Session) -> dict[str, Any]:
        capped = False
        boundary: Any = None
        if window_clauses is not None:
            stmt = select(SqlTaskBoardFile.modified, SqlTaskBoardFile.file_id).where(
                *window_clauses
            )
            if query.since is not None:
                stmt = stmt.where(SqlTaskBoardFile.modified >= query.since)
            edge = list(
                session.execute(stmt.order_by(*_newest_first()).offset(FILE_WINDOW - 1).limit(2))
            )
            if len(edge) == 2:
                capped, boundary = True, edge[0]
        stmt = select(SqlTaskBoardFile).where(
            *(window_clauses if window_clauses is not None else _scope(SqlTaskBoardFile, owner)),
            SqlTaskBoardFile.source_id == query.source_id,
            SqlTaskBoardFile.uid == query.uid,
        )
        rows = []
        for row in session.scalars(stmt):
            if query.since is not None and row.modified < query.since:
                continue
            if boundary is not None and (row.modified, row.file_id) < (
                boundary.modified,
                boundary.file_id,
            ):
                continue
            if filters.matches(row.name, row.ext, row.kind):
                rows.append(row)
        if query.order == "name":
            rows.sort(key=lambda r: (r.name.lower(), r.file_id))
        else:
            rows.sort(key=lambda r: (float(r.modified), r.file_id), reverse=True)
        host_id_by_label, host_paths_by_key = _resolve_file_hosts_and_paths(
            session,
            owner,
            rows,
            project_owner=project_owner,
            include_unowned_projects=include_unowned_projects,
        )
        files_out: list[dict[str, Any]] = []
        for row in rows:
            label = row.host.strip() if row.host else ""
            hid = host_id_by_label.get(label) if label else None
            hpath = host_paths_by_key.get((row.file_id, hid)) if hid else None
            files_out.append(_file_entry(row, host_id=hid, host_path=hpath))
        return {"files": files_out, "capped": capped}

    return store._read("read_task_files", read)


def read_docs_today(
    store: TaskBoardStore, owner: str, since: float, *, now: float | None = None
) -> dict[str, Any]:
    """Files changed since ``since``: total, count per kind and the newest few rows.

    ``since`` is the caller's local midnight; an older value is raised to
    ``TODAY_MAX_SECONDS`` ago so the count stays bounded by recent changes.
    """
    as_of = time.time() if now is None else now
    since = max(since, as_of - TODAY_MAX_SECONDS)

    def read(session: Session) -> dict[str, Any]:
        clauses = (*_scope(SqlTaskBoardFile, owner), SqlTaskBoardFile.modified >= since)
        by_kind = dict.fromkeys(KINDS, 0)
        for kind, count in session.execute(
            select(SqlTaskBoardFile.kind, func.count())
            .where(*clauses)
            .group_by(SqlTaskBoardFile.kind)
        ):
            by_kind[kind if kind in by_kind else "other"] += int(count)
        rows = session.scalars(
            select(SqlTaskBoardFile).where(*clauses).order_by(*_newest_first()).limit(TODAY_ROWS)
        )
        return {
            "n": sum(by_kind.values()),
            "by_kind": by_kind,
            "rows": [_file_entry(row) for row in rows],
        }

    return store._read("read_task_files_today", read)
